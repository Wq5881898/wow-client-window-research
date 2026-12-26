"""Generic, multi-class cast-chaining timer with AIMD lead-time calibration for WotLK 3.3.5a.

WotLK 3.3.5a has NO native 400ms spell queue (added in Cataclysm 4.0.1). Pressing the next
spell key too late creates 150-350ms idle gaps per cast; pressing too early hits
`UI_ERROR_MESSAGE: Another action is in progress` (`REASON_IN_PROGRESS = 7`).

`CastTimer` solves this generically for any caster class defined in `spell_timing_profiles.json`:
  1. Computes expected cast end from spell base cast time - talent reduction, divided by
     active haste buffs (e.g. Icy Veins 1.20x), or directly from live v20 `frostbolt_cast_ms`.
  2. Re-anchors continuously using v20 `cast_remaining_ms` to absorb pushback and mid-cast
     haste changes automatically, while exposing `pushback_detected_ms` for melee defense.
  3. Runs AIMD adaptive `lead_ms` (default 25ms, bounded [5, 80]ms):
       - Clean chain with observed `events[].at` gap > target_gap_ms -> `lead_ms += inc_ms`
       - `REASON_IN_PROGRESS` collision -> `lead_ms *= dec_factor` + `RETRY_FAST` (25ms)
  4. Enforces hard safety preemption on every read (death, <30% HP, 2+ ADDs, target dead/gone,
     out of range, or graceful/force `/stop`) and fires a `pre_decision_window_ms` (180ms)
     callback before cast completion so overkill/execute/shatter decisions happen with zero lag.
"""
from dataclasses import dataclass, field
import json
from pathlib import Path
import time


DEFAULT_SPELL_TIMING_PROFILE_PATH = Path(__file__).resolve().with_name('spell_timing_profiles.json')


@dataclass(frozen=True)
class SpellTimingSpec:
    name: str
    spell_id: int
    base_cast_ms: int = 2500
    talent_reduction_ms: int = 0
    is_instant: bool = False
    gcd_ms: int = 1500
    pushback_sensitive: bool = True
    telemetry_cast_ms_field: str = ''

    @property
    def effective_base_ms(self) -> int:
        if self.is_instant:
            return 0
        return max(100, int(self.base_cast_ms) - int(self.talent_reduction_ms))


@dataclass(frozen=True)
class AimdConfig:
    initial_lead_ms: float = 25.0
    min_lead_ms: float = 5.0
    max_lead_ms: float = 220.0
    inc_ms: float = 5.0
    dec_factor: float = 0.80
    target_gap_ms: float = 35.0
    retry_fast_ms: float = 25.0
    max_fast_retries: int = 2


@dataclass(frozen=True)
class SpellTimingProfile:
    name: str
    char_class: str
    spec: str
    min_level: int = 1
    gcd_base_ms: int = 1500
    pre_decision_window_ms: int = 180
    aimd: AimdConfig = field(default_factory=AimdConfig)
    haste_buffs: dict = field(default_factory=dict)
    spells: dict = field(default_factory=dict)

    def get_spell(self, name: str) -> SpellTimingSpec:
        key = str(name).strip().lower()
        if key in self.spells:
            return self.spells[key]
        return SpellTimingSpec(name=key, spell_id=0, base_cast_ms=2500)


def load_spell_timing_profile(profile_name=None, profile_path=None) -> SpellTimingProfile:
    """Load a `SpellTimingProfile` from `spell_timing_profiles.json`."""
    path = Path(profile_path) if profile_path is not None else DEFAULT_SPELL_TIMING_PROFILE_PATH
    if not path.is_file():
        return SpellTimingProfile(
            name=profile_name or 'mage_frost_lv40',
            char_class='MAGE',
            spec='Frost',
            min_level=40,
            haste_buffs={'icy_veins': 1.20},
            spells={
                'frostbolt': SpellTimingSpec(
                    name='frostbolt', spell_id=116, base_cast_ms=3000,
                    talent_reduction_ms=500, telemetry_cast_ms_field='frostbolt_cast_ms',
                ),
                'fireball': SpellTimingSpec(name='fireball', spell_id=133, base_cast_ms=3500),
            },
        )
    raw = json.loads(path.read_text(encoding='utf-8'))
    chosen = profile_name or raw.get('default_profile') or 'mage_frost_lv40'
    profiles = raw.get('profiles') or {}
    if chosen not in profiles:
        raise ValueError(f'unknown spell timing profile: {chosen!r}')
    p = profiles[chosen]
    aimd_raw = p.get('aimd') or {}
    aimd = AimdConfig(
        initial_lead_ms=float(aimd_raw.get('initial_lead_ms', 25.0)),
        min_lead_ms=float(aimd_raw.get('min_lead_ms', 5.0)),
        max_lead_ms=float(aimd_raw.get('max_lead_ms', 220.0)),
        inc_ms=float(aimd_raw.get('inc_ms', 5.0)),
        dec_factor=float(aimd_raw.get('dec_factor', 0.80)),
        target_gap_ms=float(aimd_raw.get('target_gap_ms', 35.0)),
        retry_fast_ms=float(aimd_raw.get('retry_fast_ms', 25.0)),
        max_fast_retries=int(aimd_raw.get('max_fast_retries', 2)),
    )
    spells = {}
    for sname, sdata in (p.get('spells') or {}).items():
        spells[sname.strip().lower()] = SpellTimingSpec(
            name=sname.strip().lower(),
            spell_id=int(sdata.get('spell_id', 0)),
            base_cast_ms=int(sdata.get('base_cast_ms', 2500)),
            talent_reduction_ms=int(sdata.get('talent_reduction_ms', 0)),
            is_instant=bool(sdata.get('is_instant', False)),
            gcd_ms=int(sdata.get('gcd_ms', p.get('gcd_base_ms', 1500))),
            pushback_sensitive=bool(sdata.get('pushback_sensitive', True)),
            telemetry_cast_ms_field=str(sdata.get('telemetry_cast_ms_field', '')),
        )
    return SpellTimingProfile(
        name=chosen,
        char_class=str(p.get('class', 'MAGE')),
        spec=str(p.get('spec', 'Frost')),
        min_level=int(p.get('min_level', 1)),
        gcd_base_ms=int(p.get('gcd_base_ms', 1500)),
        pre_decision_window_ms=int(p.get('pre_decision_window_ms', 180)),
        aimd=aimd,
        haste_buffs={k: float(v) for k, v in (p.get('haste_buffs') or {}).items()},
        spells=spells,
    )


class CastTimer:
    """Adaptive cast-chaining timer with AIMD lead_ms, v20 re-anchor, pushback detection & stats."""

    def __init__(self, profile=None, *, clock=time.monotonic):
        self.profile = profile if isinstance(profile, SpellTimingProfile) else load_spell_timing_profile(profile)
        self.clock = clock
        self.lead_ms = float(self.profile.aimd.initial_lead_ms)

        # Active cast state
        self.active_spell = None
        self.active_spell_id = 0
        self.cast_started_mono = 0.0
        self.expected_duration_ms = 0.0
        self.expected_end_mono = 0.0
        self._anchored_live_rem = False
        self.pushback_ms_this_cast = 0.0
        self.reanchors_this_cast = 0
        self.pre_decided = False

        # Session-level AIMD & telemetry stats
        self.last_cast_end_at_ms = 0
        self.cast_gaps_ms = []
        self.in_progress_collisions = 0
        self.fast_retries = 0
        self.total_pushback_ms = 0.0
        self.pushback_events = 0
        self.lead_release_count = 0

    def _clamp_lead(self, value: float) -> float:
        a = self.profile.aimd
        return max(a.min_lead_ms, min(a.max_lead_ms, float(value)))

    def compute_haste_mult(self, state: dict, *, extra_haste: float = 1.0) -> float:
        mult = max(0.2, float(extra_haste))
        for buff_key, buff_mult in self.profile.haste_buffs.items():
            if state.get(buff_key):
                mult *= float(buff_mult)
        return mult

    def expected_cast_ms(self, spell_name: str, state: dict, *, extra_haste: float = 1.0) -> float:
        spec = self.profile.get_spell(spell_name)
        if spec.is_instant:
            return 0.0
        # Prefer live v20 dynamic cast time (already includes talents + haste!) when valid.
        if spec.telemetry_cast_ms_field:
            live_ms = int(state.get(spec.telemetry_cast_ms_field) or 0)
            if 300 <= live_ms <= 6000:
                return float(live_ms)
        haste = self.compute_haste_mult(state, extra_haste=extra_haste)
        return float(spec.effective_base_ms) / haste

    def effective_gcd_ms(self, spell_name: str, state: dict, *, extra_haste: float = 1.0) -> float:
        spec = self.profile.get_spell(spell_name)
        if spec.gcd_ms <= 0:
            return 0.0
        haste = self.compute_haste_mult(state, extra_haste=extra_haste)
        return max(1000.0, float(spec.gcd_ms) / haste)

    def start_cast(self, spell_name: str, state: dict, *, now=None, extra_haste: float = 1.0) -> float:
        """Anchor a newly started cast and return its expected duration in ms."""
        t_now = self.clock() if now is None else float(now)
        spec = self.profile.get_spell(spell_name)
        dur_ms = self.expected_cast_ms(spell_name, state, extra_haste=extra_haste)
        self.active_spell = spec.name
        self.active_spell_id = spec.spell_id
        self.cast_started_mono = t_now
        self.expected_duration_ms = dur_ms
        self.pushback_ms_this_cast = 0.0
        self.reanchors_this_cast = 0
        self.pre_decided = False

        # If v20 already reports cast_remaining_ms on the start frame, anchor straight to it.
        live_rem = int(state.get('cast_remaining_ms') or 0)
        if state.get('casting') and 0 < live_rem <= 6500:
            self.expected_end_mono = t_now + live_rem / 1000.0
            self._anchored_live_rem = True
        else:
            self.expected_end_mono = t_now + dur_ms / 1000.0
            self._anchored_live_rem = False

        # Online AIMD calibration from WoW event timestamps (events[].at)
        self._calibrate_from_start_events(state, spec.spell_id)
        return dur_ms

    def _calibrate_from_start_events(self, state: dict, spell_id: int):
        """Measure actual server inter-cast gap from `events[].at` and adapt `lead_ms`."""
        events = state.get('events') or ()
        start_at = 0
        for ev in events:
            if ev.get('kind') == 1 and (not spell_id or ev.get('spell') in (0, spell_id)):
                at = int(ev.get('at') or 0)
                if at > start_at:
                    start_at = at
        if start_at > 0:
            # Prefer exact server UNIT_SPELLCAST_SUCCEEDED (kind=2) in the event ring
            # immediately preceding start_at (accurate even when early_lead_release fired
            # before the previous cast emitted kind=2).
            ring_end_at = 0
            for ev in events:
                if ev.get('kind') == 2 and (not spell_id or ev.get('spell') in (0, spell_id)):
                    at = int(ev.get('at') or 0)
                    if at > 0 and 0 <= ((start_at - at) % (1 << 32)) <= 1500 and at > ring_end_at:
                        ring_end_at = at
            ref_end_at = ring_end_at or self.last_cast_end_at_ms
            if ref_end_at > 0:
                gap_ms = (start_at - ref_end_at) % (1 << 32)
                if 0 <= gap_ms <= 1500:
                    self.cast_gaps_ms.append(gap_ms)
                    if len(self.cast_gaps_ms) > 200:
                        self.cast_gaps_ms.pop(0)
                    if gap_ms > self.profile.aimd.target_gap_ms:
                        self.lead_ms = self._clamp_lead(self.lead_ms + self.profile.aimd.inc_ms)
                self.last_cast_end_at_ms = 0

    def record_cast_finish(self, state: dict, spell_id: int = 0):
        """Record the server `events[].at` timestamp of cast completion for gap tracking."""
        if state.get('casting'):
            # Released early before cast finished; wait for exact kind=2 in next cast's event ring.
            self.last_cast_end_at_ms = 0
            return
        events = state.get('events') or ()
        end_at = 0
        for ev in events:
            if ev.get('kind') == 2 and (not spell_id or ev.get('spell') in (0, spell_id)):
                at = int(ev.get('at') or 0)
                if at > end_at:
                    end_at = at
        if end_at > 0:
            self.last_cast_end_at_ms = end_at
        elif state.get('game_ms'):
            self.last_cast_end_at_ms = int(state['game_ms'])

    def on_in_progress_collision(self) -> float:
        """AIMD Multiplicative Decrease on `REASON_IN_PROGRESS` (7). Returns RETRY_FAST delay (s)."""
        self.in_progress_collisions += 1
        self.fast_retries += 1
        self.lead_ms = self._clamp_lead(self.lead_ms * self.profile.aimd.dec_factor)
        return self.profile.aimd.retry_fast_ms / 1000.0

    def update_from_frame(self, state: dict, *, now=None) -> float:
        """Re-anchor expected end from v20 `cast_remaining_ms` and detect pushback.

        Returns estimated remaining cast time in milliseconds (`>= 0.0`).
        """
        t_now = self.clock() if now is None else float(now)
        if not state.get('casting'):
            return 0.0
        live_rem = int(state.get('cast_remaining_ms') or 0)
        if live_rem > 0:
            obs_end = t_now + live_rem / 1000.0
            if not self._anchored_live_rem:
                # First live cast_remaining_ms after start_cast() absorbs server RTT / cast-start
                # delay; anchor cleanly without misclassifying startup latency as melee pushback.
                self.expected_end_mono = obs_end
                self._anchored_live_rem = True
                self.reanchors_this_cast += 1
                return float(live_rem)
            delta_ms = (obs_end - self.expected_end_mono) * 1000.0
            if delta_ms >= 250.0:
                # Real WoW 3.3.5a spell pushback is 500ms/hit; >=250ms filters out frame/RTT jitter.
                self.pushback_ms_this_cast += delta_ms
                self.total_pushback_ms += delta_ms
                self.pushback_events += 1
                self.expected_end_mono = obs_end
                self.reanchors_this_cast += 1
            elif abs(delta_ms) > 30.0:
                # Haste change or minor capture/network jitter absorption
                self.expected_end_mono = obs_end
                self.reanchors_this_cast += 1
            return float(live_rem)
        return max(0.0, (self.expected_end_mono - t_now) * 1000.0)

    def remaining_ms(self, state: dict = None, *, now=None) -> float:
        if state is not None:
            return self.update_from_frame(state, now=now)
        t_now = self.clock() if now is None else float(now)
        return max(0.0, (self.expected_end_mono - t_now) * 1000.0)

    def in_pre_decision_window(self, rem_ms: float) -> bool:
        return 0.0 <= float(rem_ms) <= float(self.profile.pre_decision_window_ms)

    def should_release_for_next_cast(self, state: dict, rem_ms: float, *, saw_casting: bool, has_v20_rem: bool) -> bool:
        """True when cast finished OR v20 remaining cast time reached AIMD `lead_ms`."""
        if not state.get('casting') and saw_casting:
            return True
        if has_v20_rem and saw_casting and state.get('casting') and 0.0 < rem_ms <= self.lead_ms:
            self.lead_release_count += 1
            return True
        return False

    def stats(self) -> dict:
        gaps = self.cast_gaps_ms
        avg_gap = round(sum(gaps) / len(gaps), 1) if gaps else None
        p50_gap = round(sorted(gaps)[len(gaps) // 2], 1) if gaps else None
        return dict(
            profile=self.profile.name,
            lead_ms=round(self.lead_ms, 1),
            measured_gaps=len(gaps),
            avg_cast_gap_ms=avg_gap,
            p50_cast_gap_ms=p50_gap,
            in_progress_collisions=self.in_progress_collisions,
            fast_retries=self.fast_retries,
            pushback_events=self.pushback_events,
            total_pushback_ms=round(self.total_pushback_ms, 1),
            lead_release_count=self.lead_release_count,
        )
