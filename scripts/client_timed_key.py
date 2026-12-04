"""A key lease whose release timer does not depend on screenshot completion."""
import threading


class TimedKey:
    def __init__(self, send, seconds, press=True):
        self.send = send
        self.seconds = seconds
        self.expired = threading.Event()
        self.lock = threading.Lock()
        self.down = False
        self.error = None
        self.timer = None
        self.press = press

    def set(self, down):
        with self.lock:
            if down and self.expired.is_set():
                return
            self.send(down)
            self.down = down

    def _release(self):
        with self.lock:
            if self.down:
                try:
                    self.send(False)
                except Exception as exc:
                    self.error = exc
                else:
                    self.down = False
            self.expired.set()

    def __enter__(self):
        if self.seconds <= 0:
            raise ValueError('positive key lease required')
        with self.lock:
            self.down = self.press
            try:
                if self.press:
                    self.send(True)
            except Exception:
                self.send(False)
                self.down = False
                raise
        self.timer = threading.Timer(self.seconds, self._release)
        self.timer.daemon = True
        self.timer.start()
        return self

    def __exit__(self, *_):
        self.timer.cancel()
        self.timer.join()
        self._release()
        if self.error:
            raise RuntimeError('timed key release failed') from self.error
