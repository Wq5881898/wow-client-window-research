"""Audit and refresh both normal and legacy mana-gem action slots."""
from .constants import load_live_action_bar_config
from .consumable_sync import collect_action_slots_v22
from .town import ReadOnlyLuaMerchantScanner, _read_advancing, send_chat_command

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
        spell, item = rank
        held = next((i for _, i in GEMS if before['stock'].get(i)), None)
        # The realm permits only one mana gem, even across ranks. Keep the old
        # gem usable for emergencies; migrate after its normal consumption.
        pending = held is not None and held != item
        if pending:
            item = held
        rec = dict(ok=False, result='init', spell_id=spell, item_id=item, before=before,
                   upgrade_pending=pending)
        if before['cursor_busy'] or any(kind and (kind != 1 or old not in GEM_IDS)
                                            for kind, old in before['slots'].values()):
            return dict(rec, result='unsafe_slot_or_cursor')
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
        if use_v22 and rebound:
            post_seq = _read_advancing(runtime).get('sequence')
            after = sc.audit(min_sequence=post_seq)
        else:
            after = sc.audit()
        ok = bool(after['stock'].get(item) and all(v == (1, item) for v in after['slots'].values()))
        return dict(rec, ok=ok, result=('gem_verified_upgrade_pending' if pending else 'gem_verified')
                    if ok else 'gem_readback_mismatch', after=after)
    finally:
        sc.teardown()
