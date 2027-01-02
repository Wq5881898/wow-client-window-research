"""Audit and refresh both normal and legacy mana-gem action slots."""
from .constants import load_live_action_bar_config
from .consumable_sync import collect_action_slots_v22
from .town import (
    ReadOnlyLuaMerchantScanner,
    _read_advancing,
    is_chat_typing_disabled,
    send_chat_command,
)

# Highest first: Sapphire, Emerald, Ruby, Citrine, Jade, Agate.
GEMS = ((42985, 33312), (27101, 22044), (10054, 8008),
        (10053, 8007), (3552, 5513), (759, 5514))
GEM_IDS = frozenset(item for _, item in GEMS)
USE_SLOTS = (6, 68)
# Keep each chat typing chunk well inside FrameGuard's 0.7s freshness window
# (lab_driver5.type_text2 sleeps ~32-48ms/char on Windows; 10 chars <= ~0.48s).
GEM_CHAT_CHUNK_SIZE = 10


def highest_learned_gem(known):
    return next(((spell, item) for spell, item in GEMS if spell in known), None)


def highest_gem_from_mask(gem_known_mask):
    """Decode Protocol v22 `gem_known_mask` (bits 0..5) into highest `(spell_id, item_id)`."""
    mask = int(gem_known_mask or 0)
    for idx, pair in enumerate(GEMS):
        if mask & (1 << idx):
            return pair
    return None


def held_gem_from_mask(gem_stock_mask):
    """Decode Protocol v22 `gem_stock_mask` (bits 0..5) into currently held `item_id`."""
    mask = int(gem_stock_mask or 0)
    for idx, (_, item) in enumerate(GEMS):
        if mask & (1 << idx):
            return item
    return None


def mana_gem_slot_needs_sync(state):
    """Return True when Protocol v22 live telemetry proves Slot 6 can safely upgrade/rebind.

    Strictly honors HR-009 (never wastes a still-held older gem):
      - If bags hold a gem (`held`), Slot 6 needs sync iff Slot 6 shows a different gem item ID
        (e.g. bags now hold Mana Citrine 8007 while Slot 6 still points to Mana Jade 5513).
      - If bags hold NO gem (`held is None`), Slot 6 needs sync iff Slot 6 still holds an
        outdated gem rank strictly below `highest_gem_from_mask(gem_known_mask)` (safe to
        conjure highest rank and rebind Slot 6 with zero waste).
    """
    if not isinstance(state, dict) or not state.get('consumable_sync_telemetry'):
        return False
    if int(state.get('action_slot_probe_slot') or 0) != 6:
        return False
    if int(state.get('action_slot_probe_kind') or 0) != 1:
        return False
    slot6_id = int(state.get('action_slot_probe_id') or 0)
    if slot6_id not in GEM_IDS:
        return False
    held = held_gem_from_mask(state.get('gem_stock_mask', 0))
    if held is not None:
        return slot6_id != held
    highest = highest_gem_from_mask(state.get('gem_known_mask', 0))
    if highest is None:
        return False
    return slot6_id != highest[1]


def observe_verified_mana_gem_slot6(state, session_cooldowns):
    """Passively cache Slot 6's gem item ID whenever v22 carousel samples Slot 6."""
    if not isinstance(state, dict) or not isinstance(session_cooldowns, dict):
        return None
    if not state.get('consumable_sync_telemetry'):
        return None
    if int(state.get('action_slot_probe_slot') or 0) != 6:
        return None
    kind = int(state.get('action_slot_probe_kind') or 0)
    aid = int(state.get('action_slot_probe_id') or 0)
    if kind == 1 and aid in GEM_IDS:
        session_cooldowns['mana_gem_verified_slot6_item_id'] = aid
        return aid
    # Slot 6 was observed empty or non-gem; clear any stale cached gem ID.
    session_cooldowns.pop('mana_gem_verified_slot6_item_id', None)
    return None


def should_trigger_post_rest_mana_gem_sync(
    state,
    *,
    gem_before_rest,
    session_cooldowns=None,
    now=0.0,
):
    """Return True iff post-rest state genuinely warrants running `sync_mana_gem`.

    Prevents redundant 3-5s carousel audits every time a mage uses a gem in combat and
    re-conjures the *same* already-verified gem rank during rest, while still immediately
    triggering when a newly trained higher rank is conjured or Slot 6 is observed out of sync.
    """
    if not isinstance(state, dict) or state.get('combat') or state.get('dead'):
        return False
    cooldowns = session_cooldowns if isinstance(session_cooldowns, dict) else {}
    observe_verified_mana_gem_slot6(state, cooldowns)
    backoff_until = float(cooldowns.get('mana_gem_slot_sync_backoff_until', -1e9))
    if float(now) >= backoff_until and mana_gem_slot_needs_sync(state):
        return True
    if gem_before_rest is False and bool(state.get('has_mana_gem')):
        if state.get('consumable_sync_telemetry'):
            held = held_gem_from_mask(state.get('gem_stock_mask', 0))
            verified = cooldowns.get('mana_gem_verified_slot6_item_id')
            if held is not None and verified == held:
                return False
        return True
    return False


class GemProbe(ReadOnlyLuaMerchantScanner):
    # Keep every GemProbe custom /run line <= 120 chars so typing/paste stays brief
    # and never stalls or truncates in WoW 3.3.5a's chat editbox.
    SETUP_COMMANDS = ReadOnlyLuaMerchantScanner.SETUP_COMMANDS[:4] + (
        '/run function _WGA(p,s)local t,i=GetActionInfo(s)_WP(p,t=="item"and 1 or t and 2 or 0,1)_WP(p,i,4)end',
        '/run function _WGC(p)for _,s in ipairs({42985,27101,10054,10053,3552,759})do _WP(p,IsSpellKnown(s)and 1 or 0,1)end end',
        '/run function _WGI(p)for _,i in ipairs({33312,22044,8008,8007,5513,5514})do _WP(p,GetItemCount(i),1)end end',
        '/run function _WGS(i)local l=GetSpellLink(i,BOOKTYPE_SPELL) return l and l:match("spell:(%d+)")or i end',
        '/run function _WGE(p)local t,i=GetActionInfo(67)_WP(p,t=="spell"and _WGS(i)or i,4)end',
        '/run function _WGD(q)local p={}_WGC(p)_WGI(p)_WGA(p,6)_WGA(p,68)_WP(p,GetCursorInfo()and 1 or 0,1)_WGE(p)_WD(19,q,p)end',
        '/run _WGEF=_WGEF or CreateFrame("Frame") _WGERR="" _WGEF:RegisterEvent("UI_ERROR_MESSAGE")',
        '/run _WGEF:SetScript("OnEvent",function(_,_,m)_WGERR=type(m)=="string"and m or "" end)',
    )

    def audit(self):
        seq = self._next_seq()
        p = self._query_strip(f'/run _WGD({seq})', 19, seq)
        if len(p) != 27:
            raise ValueError('invalid mana gem receipt')
        return dict(known=[spell for (spell, _), bit in zip(GEMS, p[:6]) if bit],
                    stock={item: count for (_, item), count in zip(GEMS, p[6:12])},
                    slots={slot: (p[off], int.from_bytes(p[off + 1:off + 5], 'little'))
                           for slot, off in zip(USE_SLOTS, (12, 17))}, cursor_busy=bool(p[22]),
                    conjure_id=int.from_bytes(p[23:27], 'little'))

    def ui_error(self):
        seq = self._next_seq()
        p = self._query_strip(f'/run _WD(19,{seq},{{string.byte(_WGERR,1,48)}})', 19, seq)
        return p.decode('utf-8', errors='replace')

    def teardown(self):
        self.TEARDOWN_COMMAND = '/run if _WGEF then _WGEF:UnregisterAllEvents()end if _WF then _WH()_WF:Hide()end'
        super().teardown()


class LiveGemProbe:
    """Zero-chat Protocol v22 read-only replacement for `GemProbe`."""

    def __init__(self, runtime, *, max_reads=80):
        self.runtime = runtime
        self.max_reads = int(max_reads)

    def setup(self):
        st = _read_advancing(self.runtime)
        if not st.get('consumable_sync_telemetry'):
            return dict(ok=False, reason='v22_telemetry_unavailable')
        return dict(ok=True, mode='v22_live')

    def audit(self, *, min_sequence=None):
        st, slots = collect_action_slots_v22(
            lambda: _read_advancing(self.runtime),
            {6, 67, 68},
            min_sequence=min_sequence,
            max_reads=self.max_reads,
        )
        known_mask = int(st.get('gem_known_mask', 0) or 0)
        stock_mask = int(st.get('gem_stock_mask', 0) or 0)
        norm_slots = {}
        for s in USE_SLOTS:
            k, aid = slots.get(s, (0, 0))
            norm_slots[s] = (1 if k == 1 else (2 if k else 0), aid)
        c_kind, c_id = slots.get(67, (0, 0))
        return dict(
            known=[spell for idx, (spell, _) in enumerate(GEMS) if known_mask & (1 << idx)],
            stock={item: int(bool(stock_mask & (1 << idx))) for idx, (_, item) in enumerate(GEMS)},
            slots=norm_slots,
            cursor_busy=bool(st.get('cursor_busy', False)),
            conjure_id=c_id if c_kind == 2 else 0,
        )

    def ui_error(self):
        st = getattr(self.runtime, 'latest', None) or {}
        return f"last_error_reason={st.get('last_error_reason', 0)}"

    def teardown(self):
        return None


def sync_mana_gem(runtime, *, scanner=None, submit=send_chat_command, action_bar=None):
    """Never overwrite a non-gem action or claim success without item-ID readback."""
    state = _read_advancing(runtime)
    if state['dead'] or state['combat'] or state.get('speed'):
        return dict(ok=False, result='unsafe_state', final=state)
    use_v22 = scanner is None and bool(state.get('consumable_sync_telemetry'))
    sc = scanner or (
        LiveGemProbe(runtime)
        if use_v22
        else GemProbe(runtime, scanner_mode='chat_run', chunk_size=GEM_CHAT_CHUNK_SIZE)
    )
    try:
        setup = sc.setup()
        if not setup['ok']:
            return dict(ok=False, result='probe_setup_failed', detail=setup)
        before = sc.audit()
        rank = highest_learned_gem(before['known'])
        if rank is None:
            return dict(ok=False, result='no_learned_gem', before=before)
        spell, highest_item = rank
        held = next((i for _, i in GEMS if before['stock'].get(i)), None)
        # The realm permits only one mana gem, even across ranks (HR-009). Keep the old
        # gem usable for emergencies; migrate automatically after its normal consumption.
        pending = held is not None and held != highest_item
        item = held if pending else highest_item
        conjure_slot_outdated = bool(before.get('conjure_id') != spell)
        rec = dict(
            ok=False,
            result='init',
            spell_id=spell,
            item_id=item,
            highest_spell_id=spell,
            highest_item_id=highest_item,
            held_item_id=held,
            conjure_id=before.get('conjure_id'),
            conjure_slot_outdated=conjure_slot_outdated,
            before=before,
            upgrade_pending=pending,
            upgrade_hint=(
                'preserve_old_gem_until_emergency_use_then_ooc_conjure_auto_upgrades'
                if pending
                else None
            ),
        )
        if before['cursor_busy'] or any(kind and (kind != 1 or old not in GEM_IDS)
                                            for kind, old in before['slots'].values()):
            return dict(rec, result='unsafe_slot_or_cursor')

        # HR-004 Zero-Chat path: when Protocol v22 is active and chat typing is disabled
        # (default production mode), delegate conjuring / slot 67 / slot 6 rebinding to
        # `action_bar_sync.execute_action_bar_alignment` instead of blocked `/run` chat.
        if use_v22 and submit is send_chat_command and is_chat_typing_disabled():
            need_slot6_rebind = before['slots'].get(6) != (1, item)
            need_conjure = not before['stock'].get(item)
            if conjure_slot_outdated or need_slot6_rebind or need_conjure:
                from .action_bar_sync import execute_action_bar_alignment

                target_slots = (67, 6) if (need_slot6_rebind or need_conjure) else (67,)
                align = execute_action_bar_alignment(
                    runtime,
                    target_slots=target_slots,
                    allow_overwrite_non_empty=True,
                    action_bar=action_bar,
                )
                post_seq = _read_advancing(runtime).get('sequence')
                after = sc.audit(min_sequence=post_seq)
                ok = bool(
                    after['stock'].get(item)
                    and after['slots'].get(6) == (1, item)
                    and (not conjure_slot_outdated or after.get('conjure_id') == spell)
                )
                return dict(
                    rec,
                    ok=ok,
                    result=(
                        ('gem_verified_upgrade_pending' if pending else 'gem_verified')
                        if ok
                        else 'gem_zero_chat_alignment_incomplete'
                    ),
                    after=after,
                    zero_chat_alignment=align,
                )
            ok = bool(before['stock'].get(item) and before['slots'].get(6) == (1, item))
            return dict(
                rec,
                ok=ok,
                result=('gem_verified_upgrade_pending' if pending else 'gem_verified')
                if ok
                else 'gem_readback_mismatch',
                after=before,
                legacy_slot68_skipped=(before['slots'].get(68) != (1, item)),
            )

        conjured = False
        if not before['stock'].get(item):
            # The configured action is already trained and bound. Verify what it
            # actually produces; never fall back to a lower gem silently.
            bar = action_bar or load_live_action_bar_config()
            if bar.conjure_mana_gem_key is None:
                return dict(rec, result='conjure_key_missing')
            if before['conjure_id'] != spell:
                return dict(rec, result='conjure_slot_rank_mismatch')
            runtime.tap_key(bar.conjure_mana_gem_key)
            deadline = runtime.clock() + 9.0
            while runtime.running and runtime.clock() < deadline:
                st = _read_advancing(runtime)
                if st['combat'] or st['dead']:
                    return dict(rec, result='conjure_interrupted', final=st)
                if not st.get('casting') and sc.audit()['stock'].get(item):
                    break
                runtime.sleep(0.15)
            else:
                return dict(rec, result='highest_gem_missing', final=runtime.latest,
                            ui_error=sc.ui_error() if hasattr(sc, 'ui_error') else None)
            conjured = True
        rebound = False
        for slot, (kind, old) in before['slots'].items():
            if (kind, old) == (1, item):
                continue
            cond = 'not t' if kind == 0 else f't=="item" and i=={old}'
            cmd = (f'/run local t,i=GetActionInfo({slot}) if ({cond}) and not GetCursorInfo() and '
                   f'not UnitAffectingCombat("player") and GetItemCount({item})>0 then '
                   f'PickupItem({item}) PlaceAction({slot}) ClearCursor() end')
            if not submit(runtime, cmd, chunk_size=GEM_CHAT_CHUNK_SIZE).get('ok'):
                return dict(rec, result='bind_not_submitted', slot=slot)
            rebound = True
        if not conjured and not rebound:
            after = before
        elif use_v22 and rebound:
            post_seq = _read_advancing(runtime).get('sequence')
            after = sc.audit(min_sequence=post_seq)
        else:
            after = sc.audit()
        ok = bool(after['stock'].get(item) and all(v == (1, item) for v in after['slots'].values()))
        return dict(rec, ok=ok, result=('gem_verified_upgrade_pending' if pending else 'gem_verified')
                    if ok else 'gem_readback_mismatch', after=after)
    finally:
        sc.teardown()
