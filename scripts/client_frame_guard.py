"""Gate live decisions on advancing pixels after any capture interruption."""


class FrameGuard:
    def __init__(self, max_age=.7):
        self.max_age = max_age
        self.token = None
        self.changed = None
        self.recovery = None
        self.blocked = True

    def interrupt(self):
        if not self.blocked:
            self.recovery = None
        self.blocked = True

    @staticmethod
    def advances(old, new):
        return (0 < (new[0]-old[0]) % 65536 < 32768
                and 0 < (new[1]-old[1]) % 4294967296 < 2147483648)

    def observe(self, state, now):
        token = state['sequence'], state['game_ms']
        if self.changed is not None and now-self.changed > self.max_age:
            self.interrupt()
        if self.blocked:
            if self.token is not None and not 0 < (token[1]-self.token[1]) % 4294967296 < 2147483648:
                self.recovery = None
                return False
            if self.recovery is None or not self.advances(self.recovery, token):
                self.recovery = token
                return False
            self.blocked = False
        elif token == self.token:
            return True
        elif not self.advances(self.token, token):
            self.interrupt()
            self.recovery = token
            return False
        self.token, self.changed = token, now
        return True
