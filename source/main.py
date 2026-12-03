"""Quick Actions QoL:

1. Draggable Quick Actions (hotbar) panel. Since game 0.5.82 the game
   itself moves the bar by its header (hotbar.py: _hotbar_on_mouse_down /
   _hotbar_apply_drag, saved as "hotbar_pos" in options.txt), so this mod
   no longer runs its own drag. The old one faked ctx.win_w/win_h to steer
   _draw_hotbar's centred-bottom formula; with the native position (and the
   new tab-arrow column widening the panel) that would have fought the
   game's own drag and misplaced the bar.
2. Auto-launches fighters (single cargo fighters + fabricator wings) while
   the player is "in combat". Each fighter/fabricator hotbar slot gets its
   own small lock badge in its corner, toggled independently -- only the
   first such slot ever seen is locked on by default. Whenever any such
   slot exists, a small "FIGHTERS: used/total" readout is drawn in the
   panel's left margin.

   Capacity is read verbatim from the game: the Fighter Control window's
   header "used/total" is host._fighter_slot_counts, streamed by the server
   with every FABRICATOR_STATE. Nothing is parsed from the chat log.

   Each pass (one press, after its own random gap) fills a free slot (total - used - launches still in flight)
   from the locked slots in hotbar order: a slot keeps firing while it has a
   charge ready (a fabricator slot fires its upgrade ranks highest first,
   see hotbar_ranks.pick), and only when it has nothing left does the next
   locked slot get a turn.

The badges are drawn inside the retained GPU layer "hud:hotbar", whose
state key is built in Client.py's render loop and knows nothing of this
mod, so _draw_retained_gpu_layer is wrapped to fold our badge state into
the key for that one cache_id only.

Badge clicks are handled through the client.event hook and consumed, so a
click on a badge toggles it without also firing the slot under it.
"""
import os
import random
import time

_icons = {}
_install_path = [None]

_original_draw_hotbar = None
_original_draw_retained_gpu_layer = None
_original_register_hit = None
_patched_class = None

# ── Auto-launch state ────────────────────────────────────────────────────
# Per-slot lock: {slot_idx: bool}, slot_idx an index into host._hotbar (both
# tabs: 0-19). Only the first fighter/fabricator slot ever seen defaults to
# True; every other slot defaults to False.
_slot_enabled = {}
_defaults_initialized = [False]
_last_hit_time = [0.0]
_last_launch_attempt = [0.0]
_COMBAT_WINDOW_S = 12.0
# Gap before the next launch pass, drawn fresh after each pass.
_LAUNCH_CHECK_MIN_S = 0.250
_LAUNCH_CHECK_MAX_S = 0.600
_next_launch_gap = [_LAUNCH_CHECK_MAX_S]

_mod_logger = [None]
_warned = set()

# Launches we sent that the game's used/total count has not shown yet, as
# send times; and the "used" last seen, to tell when the count caught up.
_pending_launches = []
_last_used = [None]
_PENDING_HOLD_S = 1.0

# Populated every draw call so the event handler can hit-test against the
# exact rects currently on screen.
_slot_badge_rects = {}


def _warn_once(key, msg, *args):
    if key in _warned:
        return
    _warned.add(key)
    if _mod_logger[0] is not None:
        _mod_logger[0].warning(msg, *args)


def _slot_counts(host):
    """(used, total) fighter slots, exactly as the Fighter Control window's
    header shows them; None when the server sent none."""
    counts = getattr(host, "_fighter_slot_counts", None)
    try:
        return int(counts[0]), int(counts[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def _qualifying_slots(host):
    hotbar = getattr(host, "_hotbar", None) or []
    for slot_idx, binding in enumerate(hotbar):
        if binding and binding.get("item_category") in ("fighter", "fabricator"):
            yield slot_idx


def _ensure_slot_defaults(host):
    qualifying = list(_qualifying_slots(host))
    if not _defaults_initialized[0] and qualifying:
        _slot_enabled[qualifying[0]] = True
        _defaults_initialized[0] = True
    for slot_idx in qualifying:
        _slot_enabled.setdefault(slot_idx, False)


def _load_icons(pygame, install_path):
    icons_dir = os.path.join(str(install_path), "mod", "quick_actions_qol", "icons")
    for name in ("zap_on", "zap_off"):
        path = os.path.join(icons_dir, f"{name}.png")
        try:
            _icons[name] = pygame.image.load(path).convert_alpha()
        except Exception:
            _icons[name] = None


def _shown_slots(host):
    """(slot_idx, on-screen slot rect) for each fighter/fabricator slot on the
    tab the bar shows, from the rects _draw_hotbar publishes."""
    rects = getattr(host, "_hotbar_slot_rects", None) or []
    try:
        offset = int(host._hotbar_shown_offset())
    except Exception:
        offset = 0
    hotbar = getattr(host, "_hotbar", None) or []
    for pos, rect in enumerate(rects):
        slot_idx = offset + pos
        if rect is None or not (0 <= slot_idx < len(hotbar)):
            continue
        binding = hotbar[slot_idx]
        if binding and binding.get("item_category") in ("fighter", "fabricator"):
            yield slot_idx, rect


def _draw_overlay(self, pygame, screen, real_win_w):
    mouse = pygame.mouse.get_pos()
    badge_size = self._s(14)
    _slot_badge_rects.clear()
    hovered_badge = None

    for slot_idx, slot_rect in _shown_slots(self):
        badge_rect = pygame.Rect(
            slot_rect.right - badge_size - self._s(1),
            slot_rect.top + self._s(1),
            badge_size, badge_size)
        enabled = _slot_enabled.get(slot_idx, False)
        hover = badge_rect.collidepoint(mouse)
        fill = (18, 58, 48) if enabled else (18, 24, 32)
        if hover:
            fill = tuple(min(255, c + 14) for c in fill)
        border = (95, 220, 180) if enabled else (70, 84, 100)
        pygame.draw.rect(
            screen, fill, badge_rect, border_radius=self._s(3))
        pygame.draw.rect(
            screen, border, badge_rect, 1, border_radius=self._s(3))
        icon = _icons.get("zap_on" if enabled else "zap_off")
        if icon is not None:
            small = pygame.transform.smoothscale(
                icon, (badge_size - self._s(4), badge_size - self._s(4)))
            screen.blit(small, small.get_rect(center=badge_rect.center))

        _slot_badge_rects[slot_idx] = badge_rect
        if hover:
            hovered_badge = (slot_idx, badge_rect, enabled)

    if hovered_badge is not None:
        _, badge_rect, enabled = hovered_badge
        label_text = (
            "Auto-Launch: LOCKED ON" if enabled
            else "Auto-Launch: LOCKED OFF")
        font = self._instrument_font(9, bold=True)
        label = font.render(label_text.upper(), True, (228, 237, 250))
        pad_t = self._s(5)
        box = pygame.Rect(
            0, 0, label.get_width() + pad_t * 2,
            label.get_height() + pad_t * 2)
        box.midbottom = (badge_rect.centerx, badge_rect.top - self._s(4))
        box.left = max(self._s(4), min(
            box.left, real_win_w - box.width - self._s(4)))
        pygame.draw.rect(
            screen, (8, 18, 33), box, border_radius=self._s(3))
        pygame.draw.rect(
            screen, (56, 88, 138), box, 1, border_radius=self._s(3))
        screen.blit(label, (box.x + pad_t, box.y + pad_t))

    # The game's own used/total fighter slot count (the Fighter Control
    # header), in the panel's left margin.
    panel = getattr(self, "_hotbar_panel_rect", None)
    counts = _slot_counts(self)
    if (panel is not None and counts is not None
            and any(True for _ in _qualifying_slots(self))):
        count_text = f"FIGHTERS: {counts[0]}/{counts[1]}"
        count_font = self._instrument_font(10, bold=True)
        count_label = count_font.render(
            count_text, True, (185, 215, 250))
        pad_c = self._s(6)
        count_box = pygame.Rect(
            0, 0, count_label.get_width() + pad_c * 2,
            count_label.get_height() + pad_c * 2)
        count_box.midright = (panel.x - self._s(6), panel.centery)
        count_box.left = max(self._s(4), count_box.left)
        pygame.draw.rect(
            screen, (8, 18, 33), count_box, border_radius=self._s(4))
        pygame.draw.rect(
            screen, (56, 88, 138), count_box, 1, border_radius=self._s(4))
        screen.blit(count_label, (count_box.x + pad_c, count_box.y + pad_c))


def _make_draw_hotbar(pygame, original):
    def patched(self, ctx, *args, **kwargs):
        result = original(self, ctx, *args, **kwargs)
        try:
            _ensure_slot_defaults(self)
            _draw_overlay(self, pygame, ctx.screen, ctx.win_w)
        except Exception:
            _slot_badge_rects.clear()
            if _mod_logger[0] is not None and "draw" not in _warned:
                _warned.add("draw")
                _mod_logger[0].exception(
                    "quick-actions-qol: badge overlay failed; skipping it")
        return result
    return patched


def _make_draw_retained_gpu_layer(pygame, original):
    def patched(self, cache_id, ctx, state_key, draw, *args, **kwargs):
        # Forward any extra arguments the game adds (e.g. ``settled_key``) so
        # this wrapper keeps working across game updates.
        if cache_id == "hud:hotbar":
            try:
                mouse = pygame.mouse.get_pos()
                hovered = next(
                    (idx for idx, rect in _slot_badge_rects.items()
                     if rect.collidepoint(mouse)), None)
                state_key = tuple(state_key) + (
                    tuple(sorted(_slot_enabled.items())), hovered,
                    _slot_counts(self))
            except Exception:
                pass
        return original(self, cache_id, ctx, state_key, draw, *args, **kwargs)
    return patched


def _make_register_hit(original):
    def patched(self, hit, *args, **kwargs):
        result = original(self, hit, *args, **kwargs)
        try:
            tid = hit.get("target_id")
            me = self._find_my_entity()
            if me is not None and me.get("player_id") == tid:
                _last_hit_time[0] = time.monotonic()
        except Exception:
            pass
        return result
    return patched


def _in_combat(host):
    now = time.monotonic()
    if now - _last_hit_time[0] < _COMBAT_WINDOW_S:
        return True
    if getattr(host, "_targeted_pid", None) is not None:
        return True
    if getattr(host, "_targeted_npc_id", None) is not None:
        return True
    return False


def _free_slots(host, now):
    """Fighter slots a launch can still take: the game's total - used, less
    launches we sent that its count has not shown yet. None when the server
    sends no count (then one launch per pass, and the server refuses extras)."""
    counts = _slot_counts(host)
    if counts is None:
        _last_used[0] = None
        del _pending_launches[:]
        return None
    used, total = counts
    if _last_used[0] is not None and used > _last_used[0]:
        # The count caught up with that many of our launches.
        del _pending_launches[:used - _last_used[0]]
    _last_used[0] = used
    _pending_launches[:] = [
        t for t in _pending_launches if now - t < _PENDING_HOLD_S]
    return total - used - len(_pending_launches)


def _try_auto_launch(host):
    _ensure_slot_defaults(host)
    now = time.monotonic()
    if now - _last_launch_attempt[0] < _next_launch_gap[0]:
        return
    if not _in_combat(host):
        return
    _last_launch_attempt[0] = now
    _next_launch_gap[0] = random.uniform(
        _LAUNCH_CHECK_MIN_S, _LAUNCH_CHECK_MAX_S)

    hotbar = getattr(host, "_hotbar", None)
    if not hotbar:
        return
    free = _free_slots(host, now)
    if free is not None and free <= 0:
        return
    # ONE press per pass, so every press waits out its own random gap.
    # Locked slots in hotbar order: a slot keeps getting the pass while it
    # has a charge ready, and only then does the next one get a turn.
    for slot_idx, binding in enumerate(hotbar):
        if not binding or not _slot_enabled.get(slot_idx, False):
            continue
        category = binding.get("item_category")
        if category == "fighter":
            if host._hotbar_find_cargo_key(binding) is None:
                continue
        elif category == "fabricator":
            # The slot stands for every fitted upgrade rank of its type;
            # _hotbar_pick_rank is what a press fires (highest rank with a
            # charge ready, less presses still on their way).
            if host._hotbar_pick_rank(binding) is None:
                continue
        else:
            continue
        host._hotbar_activate_slot(slot_idx)
        _pending_launches.append(now)
        return


def _on_frame_begin(host, render_target):
    try:
        _try_auto_launch(host)
    except Exception:
        if _mod_logger[0] is not None and "launch" not in _warned:
            _warned.add("launch")
            _mod_logger[0].exception(
                "quick-actions-qol: auto-launch failed (logged once)")


def _on_event(host, pygame, event, screen):
    if (getattr(host, "_disconnected", False)
            or getattr(host, "_esc_menu_open", False)
            or getattr(host, "_options_open", False)):
        return None

    if getattr(event, "button", None) != 1:
        return None
    if event.type == pygame.MOUSEBUTTONUP:
        # Swallow only the release of a press we took, so a drag or drop
        # that merely ends over a badge still reaches the game.
        if _badge_press[0]:
            _badge_press[0] = False
            return True
        return None
    if event.type != pygame.MOUSEBUTTONDOWN:
        return None
    # Leave the press to the game while something is carried to the bar,
    # or when a window above the bar owns the pointer.
    if (getattr(host, "_hotbar_drag_item", None) is not None
            or getattr(host, "_hotbar_move_src", None) is not None):
        return None
    for slot_idx, badge_rect in _slot_badge_rects.items():
        if not badge_rect.collidepoint(event.pos):
            continue
        windows = getattr(host, "_gui_windows", None)
        try:
            if (windows is not None and not windows.route_pointer(
                    event.pos, focus=False).allows("hotbar")):
                return None
        except Exception:
            pass
        _slot_enabled[slot_idx] = not _slot_enabled.get(slot_idx, False)
        # Consumed: since 0.5.82 a press on a slot is recorded and its
        # release fires the slot, so the badge must not reach it.
        _badge_press[0] = True
        return True
    return None


_badge_press = [False]


def _on_startup(host, pygame, screen):
    global _original_draw_hotbar, _original_draw_retained_gpu_layer
    global _original_register_hit, _patched_class

    _load_icons(pygame, _install_path[0])

    cls = type(host)
    _patched_class = cls

    if hasattr(cls, "_draw_hotbar") and hasattr(cls, "_draw_retained_gpu_layer"):
        _original_draw_hotbar = cls._draw_hotbar
        cls._draw_hotbar = _make_draw_hotbar(pygame, _original_draw_hotbar)
        _original_draw_retained_gpu_layer = cls._draw_retained_gpu_layer
        cls._draw_retained_gpu_layer = _make_draw_retained_gpu_layer(
            pygame, _original_draw_retained_gpu_layer)
    else:
        _warn_once("nohotbar", "quick-actions-qol: hotbar draw hooks missing; "
                   "lock badges disabled")

    if hasattr(cls, "register_hit"):
        _original_register_hit = cls.register_hit
        cls.register_hit = _make_register_hit(_original_register_hit)
    else:
        _warn_once("nohit", "quick-actions-qol: register_hit missing; "
                   "combat detected from targets only")


def _on_shutdown(*_args, **_kwargs):
    if _patched_class is None:
        return
    if _original_draw_hotbar is not None:
        _patched_class._draw_hotbar = _original_draw_hotbar
    if _original_draw_retained_gpu_layer is not None:
        _patched_class._draw_retained_gpu_layer = _original_draw_retained_gpu_layer
    if _original_register_hit is not None:
        _patched_class.register_hit = _original_register_hit


def apply(api):
    _install_path[0] = api.install_path
    _mod_logger[0] = api.logger
    api.on("client.startup", _on_startup)
    api.on("client.frame.begin", _on_frame_begin)
    api.on("client.event", _on_event)
    api.on("loader.shutdown", _on_shutdown)
    api.logger.info("quick-actions-qol ready, waiting for client.startup")
