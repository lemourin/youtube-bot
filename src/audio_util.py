import asyncio
import dataclasses
import inspect
import os
import pathlib
import subprocess
import tempfile
import threading
from collections.abc import Awaitable, Callable, Coroutine, MutableSequence, Sequence
from concurrent.futures import Executor
from typing import Any

import zmq

from .util import PlaybackOptions, audio_filter_graph, ytdl_time_range

AUDIO_PACKET_SIZE = 3840
ZMQ_TIMEOUT_MS = 1000


class PlaybackOptionsError(Exception):
    pass


def _escape_path(value: str) -> str:
    if os.name == "nt":
        return pathlib.Path(value).as_posix().replace(":", "\\\\:")
    return value


def _create_yt_dlp_process(
    url: str, options: PlaybackOptions
) -> subprocess.Popen[bytes]:
    print(f"[ ] YTDLBuffer creating process for {url}")
    args = [
        "yt-dlp",
        "--no-playlist",
        "-x",
        "--cookies",
        "cookie.txt",
        "-o",
        "-",
        "--download-sections",
        "*from-url",
    ]
    range_opt = ytdl_time_range(options)
    if range_opt:
        args.append("--download-sections")
        args.append(f"*{range_opt}")
    args += ["--", url]
    print("[ ] yt-dlp", *args)
    return subprocess.Popen(
        args=args,
        stdout=asyncio.subprocess.PIPE,
        bufsize=1024 * 1024,
    )


class YTDLStreamAudio:
    def __init__(self, url: str, options: PlaybackOptions) -> None:
        if options.nightcore_factor is None:
            options.nightcore_factor = 1.0
        if options.bassboost_factor is None:
            options.bassboost_factor = 0.0
        if options.volume is None:
            options.volume = 1.0

        self._temporary_file = tempfile.NamedTemporaryFile()  # noqa: SIM115
        try:
            self._read_proc = _create_yt_dlp_process(url, options)
        except Exception:
            self._temporary_file.close()
            raise

        try:
            self._proc = subprocess.Popen(
                args=[
                    "ffmpeg",
                    "-i",
                    "-",
                    "-f",
                    "s16le",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-blocksize",
                    "8192",
                    "-vn",
                    "-loglevel",
                    "error",
                    "-af",
                    f"azmq=b=ipc\\\\://{_escape_path(self._temporary_file.name)},{audio_filter_graph(options)}",
                    "-",
                ],
                stdin=self._read_proc.stdout,
                stdout=subprocess.PIPE,
            )
        except Exception:
            self._read_proc.terminate()
            self._read_proc.wait()
            self._temporary_file.close()
            raise
        finally:
            if self._read_proc.stdout is not None:
                self._read_proc.stdout.close()

    def read(self, count: int) -> bytes:
        assert self._proc.stdout is not None
        return self._proc.stdout.read(count)

    def cleanup(self) -> None:
        print("[ ] YTDLStreamAudio cleanup")
        self._temporary_file.close()

        self._proc.kill()
        self._proc.wait()

        self._read_proc.terminate()
        self._read_proc.wait()

    @staticmethod
    def __send_string(socket: zmq.SyncSocket, command: str) -> None:
        socket.send_string(command)
        response = socket.recv_string()
        if not response.startswith("0 "):
            raise PlaybackOptionsError(f"ffmpeg rejected `{command}`: {response}")

    def set_options(self, options: PlaybackOptions) -> None:
        with zmq.Context() as context:
            socket = context.socket(zmq.REQ)
            socket.setsockopt(zmq.LINGER, 0)
            socket.setsockopt(zmq.SNDTIMEO, ZMQ_TIMEOUT_MS)
            socket.setsockopt(zmq.RCVTIMEO, ZMQ_TIMEOUT_MS)
            try:
                with socket.connect(f"ipc://{self._temporary_file.name}"):
                    if options.nightcore_factor is not None:
                        self.__send_string(
                            socket, f"rubberband@1 tempo {options.nightcore_factor}"
                        )
                        self.__send_string(
                            socket, f"rubberband@1 pitch {options.nightcore_factor}"
                        )
                    if options.bassboost_factor is not None:
                        self.__send_string(
                            socket, f"bass@1 g {options.bassboost_factor}"
                        )
                    if options.volume is not None:
                        self.__send_string(socket, f"volume@1 volume {options.volume}")
            except zmq.Again as e:
                raise PlaybackOptionsError("ffmpeg did not respond.") from e
            finally:
                socket.close()


@dataclasses.dataclass
class AudioTrack:
    url: str
    title: str
    track_id: int
    playback_options: PlaybackOptions
    on_enqueue: Callable[[], Awaitable[None]] | None = None
    on_dequeue: Callable[[], Awaitable[None]] | None = None
    lock: asyncio.Lock = dataclasses.field(
        default_factory=asyncio.Lock, init=False, repr=False, compare=False
    )
    on_enqueue_time: int | None = None
    can_edit_message: bool = True
    user_data: Any = None


class LazyAudioSource:
    def __init__(self, track: AudioTrack) -> None:
        self.track = track
        self.source: YTDLStreamAudio | None = None
        self.lock = threading.Lock()
        self.playback_id: int | None = None
        self.removed = False

    def remove(self) -> None:
        self.removed = True

    def prefetch(self) -> None:
        with self.lock:
            self._prefetch()

    def _prefetch(self) -> None:
        if self.source is None and not self.removed:
            self.source = YTDLStreamAudio(self.track.url, self.track.playback_options)

    def cleanup(self) -> None:
        with self.lock:
            if self.source:
                self.source.cleanup()
                self.source = None
                self.playback_id = None

    def read(self, count: int) -> bytes:
        with self.lock:
            try:
                self._prefetch()
            except Exception as e:  # noqa: BLE001
                print(f"[!] failed to start {self.track.url} {e}")
                return b""
            source = self.source
        if source is None:
            return b""
        data = source.read(count)
        if len(data) != count:
            return b""
        return data


async def _invoke(callbacks: Sequence[Callable[[], None] | Awaitable[None]]):
    async_funcs = [i for i in callbacks if inspect.iscoroutine(i)]
    sync_funcs = [i for i in callbacks if not inspect.iscoroutine(i)]

    def f():
        for i in sync_funcs:
            try:
                i()  # type: ignore
            except Exception as e:  # noqa: BLE001
                print(f"[!] queue callback failed {e}")

    results = await asyncio.gather(
        asyncio.to_thread(f), *async_funcs, return_exceptions=True
    )
    for result in results:
        if isinstance(result, BaseException):
            print(f"[!] queue callback failed {result}")


@dataclasses.dataclass
class AudioChunk:
    data: bytes
    playback_id: int


class YTDLQueuedStreamAudio:
    def __init__(
        self,
        executor: Executor,
        on_enqueued: Callable[[AudioTrack], Coroutine[Any, Any, None]],
        on_dequeued: Callable[[AudioTrack], Coroutine[Any, Any, None]],
    ) -> None:
        super().__init__()
        self.main_loop = asyncio.get_event_loop()
        self.executor = executor
        self.queue: list[LazyAudioSource] = []
        self.lock = threading.Lock()
        self.zeros = b"\0" * AUDIO_PACKET_SIZE
        self.current_playback_id = 0
        self.on_enqueued = on_enqueued
        self.on_dequeued = on_dequeued

    async def add(self, track: AudioTrack) -> None:
        callbacks: MutableSequence[Callable[[], None] | Awaitable[None]] = []
        with self.lock:
            print(f"[ ] adding {track.url} to queue")
            source = LazyAudioSource(track)
            self.queue.append(source)
            if len(self.queue) == 1:
                callbacks.append(self.on_enqueued(source.track))
            callbacks += self.__prefetch()
        await _invoke(callbacks)

    async def skip(
        self,
        track_id: int | None = None,
        on_drain: Callable[[int], None] | None = None,
    ) -> None:
        callbacks: MutableSequence[Callable[[], None] | Awaitable[None]] = []
        with self.lock:
            if not self.queue:
                return

            d = None
            if track_id is None:
                d = 0
            else:
                d = self.__current_position(track_id)

            if d is None:
                return

            if d == 0 and on_drain is not None:
                on_drain(self.__drain_id(self.queue[0]))
            self.queue[d].remove()
            callbacks.append(self.queue[d].cleanup)
            callbacks.append(self.on_dequeued(self.queue[d].track))
            self.queue.pop(d)
            if d == 0 and len(self.queue) > 0:
                callbacks.append(self.on_enqueued(self.queue[0].track))

            callbacks += self.__prefetch()

        await _invoke(callbacks)

    async def play_now(
        self,
        track: AudioTrack,
        on_drain: Callable[[int], None] | None = None,
    ) -> None:
        callbacks: MutableSequence[Callable[[], None] | Awaitable[None]] = []
        with self.lock:
            position = self.__current_position(track.track_id)
            if position == 0:
                return

            if self.queue:
                if on_drain is not None:
                    on_drain(self.__drain_id(self.queue[0]))
                self.queue[0].remove()
                callbacks.append(self.on_dequeued(self.queue[0].track))
                callbacks.append(self.queue[0].cleanup)
                self.queue.pop(0)

            if position is None:
                e = LazyAudioSource(track)
                self.queue.insert(0, e)
                callbacks.append(self.on_enqueued(e.track))
            else:
                position -= 1
                e = self.queue.pop(position)
                self.queue.insert(0, e)
                callbacks.append(self.on_enqueued(e.track))

            callbacks += self.__prefetch()

        await _invoke(callbacks)

    def read(self, count: int) -> AudioChunk:
        while True:
            with self.lock:
                if not self.queue:
                    print("[ ] queue empty")
                    return AudioChunk(data=b"", playback_id=-1)
                source = self.queue[0]
                if source.playback_id is None:
                    self.current_playback_id += 1
                    source.playback_id = self.current_playback_id
                playback_id = source.playback_id

            c = source.read(count)
            if len(c) == count:
                return AudioChunk(c, playback_id)

            # Short read. If the source is still the head, the track ended.
            # Otherwise it was removed (skip/play_now/cleanup) while we read it,
            # so the short read means it was killed: retry with the new head.
            with self.lock:
                if self.queue and self.queue[0] is source:
                    print("[ ] advancing queue")
                    if len(self.queue) > 1:
                        c = c + self.zeros[len(c) :]
                    source.remove()
                    self.executor.submit(source.cleanup)
                    self.queue = self.queue[1:]
                    asyncio.run_coroutine_threadsafe(
                        self.on_dequeued(source.track), self.main_loop
                    )
                    if len(self.queue) >= 1:
                        asyncio.run_coroutine_threadsafe(
                            self.on_enqueued(self.queue[0].track), self.main_loop
                        )
                    if len(self.queue) >= 2:
                        self.executor.submit(self.queue[1].prefetch)
                    return AudioChunk(c, playback_id)

    def cleanup(self) -> None:
        with self.lock:
            print("[ ] YTDLQueuedStreamAudio cleanup")
            for a in self.queue:
                a.remove()
                asyncio.ensure_future(self.on_dequeued(a.track))
                self.executor.submit(a.cleanup)
            self.queue = []

    def current_track_id(self) -> int | None:
        with self.lock:
            if not self.queue:
                return None
            return self.queue[0].track.track_id

    def set_options(
        self, options: PlaybackOptions, update: Callable[[AudioTrack], None]
    ) -> bool:
        with self.lock:
            if not self.queue:
                return False
            entry = self.queue[0]
            source = entry.source
            if source is None:
                return False
        source.set_options(options)
        update(entry.track)
        return True

    def current_position(self, track_id: int) -> int | None:
        with self.lock:
            return self.__current_position(track_id)

    def __current_position(self, track_id: int) -> int | None:
        for i, e in enumerate(self.queue):
            if e.track.track_id == track_id:
                return i
        return None

    def __drain_id(self, entry: LazyAudioSource) -> int:
        if entry.playback_id is not None:
            return entry.playback_id
        return self.current_playback_id

    def __prefetch(self) -> list[Callable[[], None]]:
        callbacks = []
        if len(self.queue) >= 1:
            callbacks.append(self.queue[0].prefetch)
        if len(self.queue) >= 2:
            callbacks.append(self.queue[1].prefetch)
        if len(self.queue) >= 3:
            callbacks.append(self.queue[2].cleanup)
        return callbacks


class BufferedAudioSource:
    def __init__(
        self, source: YTDLQueuedStreamAudio, executor: Executor, chunk_size: int
    ) -> None:
        self.done = False
        self.max_chunk_count = 256
        self.preload_chunk_count = 128
        self.source = source
        self.executor = executor
        self.chunk_size = chunk_size
        self.chunks: list[AudioChunk] = []
        self.access_sem = threading.Lock()
        self.chunk_sem = threading.Semaphore(value=0)
        self.cv = threading.Condition(self.access_sem)
        self.future = self.executor.submit(self.__fetcher_task)
        self.min_playback_id = -1
        with self.chunk_sem:
            pass

    def drain(self, playback_id: int) -> None:
        with self.access_sem:
            self.min_playback_id = max(self.min_playback_id, playback_id + 1)

    def is_done(self) -> bool:
        with self.access_sem:
            return self.done

    def read(self) -> bytes:
        # print("[ ] BufferedAudioSource read")
        if not self.chunk_sem.acquire(timeout=0.010):
            return b"\0" * AUDIO_PACKET_SIZE
        self.access_sem.acquire()

        if not self.chunks:
            print("[ ] BufferedAudioSource finished")
            self.chunk_sem.release()
            self.access_sem.release()
            return b""

        c = self.chunks[0]
        self.chunks = self.chunks[1:]
        if len(self.chunks) == self.max_chunk_count - 1:
            self.cv.notify()

        if c.playback_id < self.min_playback_id:
            self.access_sem.release()
            return self.read()

        self.access_sem.release()
        return c.data

    def cleanup(self) -> None:
        print("[ ] BufferedAudioSource cleanup")
        with self.access_sem:
            self.done = True
            self.cv.notify()
        self.future.result()

    def __fetcher_task(self) -> None:
        chunks_pending = 0
        while True:
            with self.access_sem:
                self.cv.wait_for(
                    lambda: len(self.chunks) < self.max_chunk_count or self.done
                )
                if self.done:
                    print("[ ] BufferedAudioSource fetcher stopped, close event")
                    self.chunk_sem.release(chunks_pending + 1)
                    break

            try:
                chunk = self.source.read(self.chunk_size)
            except Exception as e:  # noqa: BLE001
                print(f"[!] BufferedAudioSource fetcher failed {e}")
                chunk = AudioChunk(data=b"", playback_id=-1)
            if len(chunk.data) == 0:
                self.chunk_sem.release(chunks_pending + 1)
                self.done = True
                print("[ ] BufferedAudioSource fetcher stopped, finished")
                break
            with self.access_sem:
                self.chunks.append(chunk)
                chunks_pending += 1
                if len(self.chunks) >= self.preload_chunk_count:
                    self.chunk_sem.release(chunks_pending)
                    chunks_pending = 0
