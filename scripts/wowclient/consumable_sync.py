"""HR-010: Auto-sync highest learned conjured water/food ranks to action slots 9 and 0.

Mirrors the safety invariants of `mana_gem.py`:
- Never overwrite a non-consumable action slot.
- Never run while dead, in combat, or moving.
- Always verify item-ID readback before reporting `ok=True`.
"""
from __future__ import annotations

from typing import Callable


# WotLK 3.3.5a (spell_id, item_id, label), ordered highest rank -> lowest rank.
CONJURED_WATER_RANKS: tuple[tuple[int, int, str], ...] = (
    (27090, 22018, 'Conjured Glacier Water'),
    (37420, 30703, 'Conjured Mountain Spring Water'),
    (10140, 8079, 'Conjured Crystal Water'),
    (10139, 8078, 'Conjured Sparkling Water'),
    (10138, 8077, 'Conjured Mineral Water'),
    (6127, 3772, 'Conjured Spring Water'),
    (5506, 2136, 'Conjured Purified Water'),
    (5505, 2288, 'Conjured Fresh Water'),
    (5504, 5350, 'Conjured Water'),
)

CONJURED_FOOD_RANKS: tuple[tuple[int, int, str], ...] = (
    (33717, 22019, 'Conjured Croissant'),
    (28612, 22895, 'Conjured Cinnamon Roll'),
    (10145, 8076, 'Conjured Sweet Roll'),
    (10144, 8075, 'Conjured Sourdough'),
    (6129, 1487, 'Conjured Pumpernickel'),
    (990, 1114, 'Conjured Rye'),
    (597, 1113, 'Conjured Bread'),
    (587, 5349, 'Conjured Muffin'),
)

# Ascending 1-based rank tables matching `WowProbeLive.lua` Protocol v22 `water_food_ranks`.
WATER_RANKS_ASC: tuple[tuple[int, int], ...] = tuple((s, i) for s, i, _ in reversed(CONJURED_WATER_RANKS))
FOOD_RANKS_ASC: tuple[tuple[int, int], ...] = tuple((s, i) for s, i, _ in reversed(CONJURED_FOOD_RANKS))

WATER_ITEM_IDS = frozenset(item for _, item, _ in CONJURED_WATER_RANKS)
FOOD_ITEM_IDS = frozenset(item for _, item, _ in CONJURED_FOOD_RANKS)

# Standard Bar 1 action slots for `water_key="9"` and `food_key="0"`.
DEFAULT_WATER_SLOT = 9
DEFAULT_FOOD_SLOT = 10


def highest_learned_rank(
    known_spells: set[int] | frozenset[int] | list[int] | tuple[int, ...],
    ranks: tuple[tuple[int, int, str], ...],
) -> tuple[int, int, str] | None:
    """Return the highest `(spell_id, item_id, label)` present in `known_spells`."""
    known = set(int(s) for s in known_spells)
    for entry in ranks:
        if entry[0] in known:
            return entry
    return None


def _slot_is_safe_for_consumable(slot_state: tuple[int, int] | None, allowed_item_ids: frozenset[int]) -> bool:
    """Return True iff slot is empty `(0, 0)` or already holds a known conjured item of the same kind."""
    if slot_state is None:
        return True
    kind, item_id = int(slot_state[0]), int(slot_state[1])
    if kind == 0:
        return True
    return kind == 1 and item_id in allowed_item_ids


def plan_consumable_slot_sync(
    audit: dict,
    *,
    water_slot: int = DEFAULT_WATER_SLOT,
    food_slot: int = DEFAULT_FOOD_SLOT,
) -> dict:
    """Compute slot updates needed for conjured water/food without touching WoW.

    `audit` keys:
      - `known`: iterable of learned spell IDs
      - `stock`: dict `{item_id: count}`
      - `slots`: dict `{slot_idx: (action_kind, item_id)}` (`kind=0` empty, `1` item, `2` spell/other)
      - `cursor_busy`: optional bool
    """
    if audit.get('cursor_busy'):
        return dict(ok=False, reason='cursor_busy', actions=())

    known = audit.get('known') or ()
    stock = audit.get('stock') or {}
    slots = audit.get('slots') or {}
    actions = []

    for label, ranks, allowed_ids, slot_idx in (
        ('water', CONJURED_WATER_RANKS, WATER_ITEM_IDS, int(water_slot)),
        ('food', CONJURED_FOOD_RANKS, FOOD_ITEM_IDS, int(food_slot)),
    ):
        target = highest_learned_rank(known, ranks)
        if target is None:
            continue
        spell_id, item_id, item_name = target
        cur_slot = slots.get(slot_idx)
        if not _slot_is_safe_for_consumable(cur_slot, allowed_ids):
            return dict(
                ok=False,
                reason=f'unsafe_non_{label}_slot',
                slot=slot_idx,
                current=cur_slot,
                actions=(),
            )
        if cur_slot is not None and (int(cur_slot[0]), int(cur_slot[1])) == (1, item_id):
            continue
        actions.append(dict(
            kind=label,
            slot=slot_idx,
            spell_id=spell_id,
            item_id=item_id,
            item_name=item_name,
            needs_conjure=int(stock.get(item_id, 0)) <= 0,
        ))

    return dict(ok=True, reason='sync_planned' if actions else 'already_synced', actions=tuple(actions))


def sync_conjured_consumables(
    state: dict,
    *,
    audit_fn: Callable[[], dict],
    conjure_fn: Callable[[str, int, int], dict] | None = None,
    place_fn: Callable[[int, int], dict],
    water_slot: int = DEFAULT_WATER_SLOT,
    food_slot: int = DEFAULT_FOOD_SLOT,
) -> dict:
    """Execute HR-010 consumable slot sync with safety gates and item-ID readback verification."""
    if state.get('dead') or state.get('combat') or state.get('speed'):
        return dict(ok=False, result='unsafe_state', actions=())

    before = audit_fn()
    plan = plan_consumable_slot_sync(before, water_slot=water_slot, food_slot=food_slot)
    if not plan['ok']:
        return dict(ok=False, result=plan['reason'], plan=plan, before=before)
    actions = plan['actions']
    if not actions:
        return dict(ok=True, result='already_synced', actions=(), before=before, after=before)

    for act in actions:
        if act['needs_conjure']:
            if conjure_fn is None:
                return dict(ok=False, result='conjure_fn_required', failed_action=act, before=before)
            cres = conjure_fn(act['kind'], act['spell_id'], act['item_id'])
            if not (cres is True or (isinstance(cres, dict) and cres.get('ok', False))):
                return dict(ok=False, result='conjure_failed', failed_action=act, detail=cres, before=before)
        pres = place_fn(act['slot'], act['item_id'])
        if not (pres is True or (isinstance(pres, dict) and pres.get('ok', False))):
            return dict(ok=False, result='place_failed', failed_action=act, detail=pres, before=before)

    after = audit_fn()
    after_slots = after.get('slots') or {}
    mismatches = []
    for act in actions:
        got = after_slots.get(act['slot'])
        if got is None or (int(got[0]), int(got[1])) != (1, act['item_id']):
            mismatches.append(dict(slot=act['slot'], expected=act['item_id'], got=got))
    if mismatches:
        return dict(ok=False, result='readback_mismatch', mismatches=tuple(mismatches), before=before, after=after)

    return dict(ok=True, result='consumables_synced', actions=actions, before=before, after=after)


def collect_action_slots_v22(
    read_fn: Callable[[], dict],
    required_slots: set[int] | frozenset[int] | tuple[int, ...],
    *,
    min_sequence: int | None = None,
    max_reads: int = 80,
) -> tuple[dict, dict[int, tuple[int, int]]]:
    """Accumulate read-only Protocol v22 carousel frames until all `required_slots` are observed."""
    need = {int(s) for s in required_slots}
    observed: dict[int, tuple[int, int]] = {}
    latest: dict = {}
    for _ in range(max(1, int(max_reads))):
        st = read_fn()
        latest = st
        if not st.get('consumable_sync_telemetry'):
            continue
        if min_sequence is not None:
            delta = (int(st.get('sequence', 0)) - int(min_sequence)) % 65536
            if delta == 0 or delta >= 32768:
                continue
        slot = int(st.get('action_slot_probe_slot', 0) or 0)
        if slot in need:
            observed[slot] = (
                int(st.get('action_slot_probe_kind', 0) or 0),
                int(st.get('action_slot_probe_id', 0) or 0),
            )
            if len(observed) >= len(need):
                break
    return latest, observed


def build_v22_consumable_audit(
    read_fn: Callable[[], dict],
    *,
    water_slot: int = DEFAULT_WATER_SLOT,
    food_slot: int = DEFAULT_FOOD_SLOT,
    min_sequence: int | None = None,
    max_reads: int = 80,
) -> dict:
    """Build a zero-chat `plan_consumable_slot_sync` audit dict directly from Protocol v22 frames."""
    latest, slots = collect_action_slots_v22(
        read_fn,
        (int(water_slot), int(food_slot)),
        min_sequence=min_sequence,
        max_reads=max_reads,
    )
    w_idx = int(latest.get('highest_water_rank_idx', 0) or 0)
    f_idx = int(latest.get('highest_food_rank_idx', 0) or 0)
    known = []
    stock = {}
    if 1 <= w_idx <= len(WATER_RANKS_ASC):
        w_spell, w_item = WATER_RANKS_ASC[w_idx - 1]
        known.append(w_spell)
        stock[w_item] = int(latest.get('highest_water_count', 0) or 0)
    if 1 <= f_idx <= len(FOOD_RANKS_ASC):
        f_spell, f_item = FOOD_RANKS_ASC[f_idx - 1]
        known.append(f_spell)
        stock[f_item] = int(latest.get('highest_food_count', 0) or 0)
    return dict(
        known=tuple(known),
        stock=stock,
        slots=slots,
        cursor_busy=bool(latest.get('cursor_busy', False)),
        v22_telemetry=bool(latest.get('consumable_sync_telemetry', False)),
    )
