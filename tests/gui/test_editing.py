import dataclasses

import pytest

from duskcurve.daemon.config import KeypointConfig, default_config, dump_config, load_config
from duskcurve.daemon.rules import Rule, WindowState, resolve_rules, rule_matches
from duskcurve.gui.editing import (
    add_rule,
    config_to_keypoint,
    delete_keypoint,
    delete_rule,
    effective_keypoints,
    fork_to_custom,
    insert_keypoint,
    keypoint_to_config,
    mode_keypoints,
    move_rule,
    replace_rule,
    set_keypoint_anchor,
    set_keypoint_kelvin,
    shift_keypoint_time,
    with_keypoints,
    with_rules,
)
from duskcurve.gui.protocol import Status, WindowStatus
from duskcurve.gui.rules_logic import (
    _app_choices,
    _app_names,
    _rule_validation_error,
    _summarize,
    _window_states,
    _winning_indices,
)
from duskcurve.schedule.curve import ClockAnchor, EventAnchor, Keypoint
from duskcurve.schedule.modes import MODES


def test_event_keypoint_round_trips():
    kp = Keypoint(EventAnchor("sunset", -60), 3400.0, easing="smoothstep")
    kc = keypoint_to_config(kp)
    assert kc == KeypointConfig(anchor="sunset", kelvin=3400.0, offset_min=-60, easing="smoothstep")
    assert config_to_keypoint(kc) == kp


def test_clock_keypoint_round_trips():
    kp = Keypoint(ClockAnchor(22, 30), 2700.0, easing="linear")
    kc = keypoint_to_config(kp)
    assert kc == KeypointConfig(anchor="22:30", kelvin=2700.0, offset_min=0, easing="linear")
    assert config_to_keypoint(kc) == kp


def test_clock_anchor_is_zero_padded():
    assert keypoint_to_config(Keypoint(ClockAnchor(7, 5), 6500)).anchor == "07:05"


def test_config_to_keypoint_ignores_offset_on_a_clock_anchor():
    kc = KeypointConfig(anchor="08:00", kelvin=6500, offset_min=99)
    assert config_to_keypoint(kc).anchor == ClockAnchor(8, 0)


@pytest.mark.parametrize("mode", sorted(MODES))
def test_every_builtin_mode_round_trips_through_config_and_validation(mode):
    # The strongest gate on the conversion: fork each built-in, serialize it the
    # way the GUI will, and prove the daemon's own validator accepts it and the
    # keypoints survive unchanged.
    kps = mode_keypoints(mode)
    assert len(kps) == len(MODES[mode].keypoints)
    cfg = with_keypoints(default_config(), kps)
    reloaded = load_config(dump_config(cfg))
    assert reloaded.mode == "custom"
    assert reloaded.custom_keypoints == kps


@pytest.mark.parametrize("mode", sorted(MODES))
def test_mode_keypoints_match_the_curve_they_came_from(mode):
    assert mode_keypoints(mode) == tuple(keypoint_to_config(k) for k in MODES[mode].keypoints)


def test_mode_keypoints_rejects_an_unknown_mode():
    with pytest.raises(KeyError):
        mode_keypoints("no_such_mode")


def test_effective_keypoints_uses_the_builtin_curve_when_not_custom():
    cfg = default_config()
    assert cfg.mode != "custom"
    assert effective_keypoints(cfg) == mode_keypoints(cfg.mode)


def test_effective_keypoints_uses_custom_keypoints_in_custom_mode():
    kps = (KeypointConfig("08:00", 6500), KeypointConfig("22:00", 2700))
    cfg = with_keypoints(default_config(), kps)
    assert effective_keypoints(cfg) == kps


def test_fork_to_custom_copies_the_builtin_curve():
    cfg = default_config()
    forked = fork_to_custom(cfg)
    assert forked.mode == "custom"
    assert forked.custom_keypoints == mode_keypoints(cfg.mode)


def test_fork_to_custom_is_idempotent():
    once = fork_to_custom(default_config())
    assert fork_to_custom(once) == once


def test_fork_to_custom_restores_a_parked_fork_instead_of_overwriting_it():
    # After switching the mode away from custom, custom_keypoints stay parked in
    # the config; selecting Custom again must restore the user's own curve.
    parked = (KeypointConfig("08:00", 6500.0), KeypointConfig("21:15", 2100.0))
    cfg = dataclasses.replace(default_config(), mode="classic", custom_keypoints=parked)
    forked = fork_to_custom(cfg)
    assert forked.mode == "custom"
    assert forked.custom_keypoints == parked
    assert forked.custom_keypoints != mode_keypoints("classic")


def test_fork_to_custom_round_trips_through_the_real_config_serializer():
    # The full GUI journey, through the daemon's own validator: fork, edit,
    # switch to a built-in, persist, switch back.
    forked = fork_to_custom(default_config())
    edited = with_keypoints(
        forked,
        set_keypoint_kelvin(
            forked.custom_keypoints,
            1,
            3300.0,
            min_kelvin=forked.min_kelvin,
            max_kelvin=forked.max_kelvin,
        ),
    )
    parked = dataclasses.replace(edited, mode="classic")
    persisted = load_config(dump_config(parked))
    assert persisted.custom_keypoints == edited.custom_keypoints
    restored = fork_to_custom(persisted)
    assert restored.mode == "custom"
    assert restored.custom_keypoints == edited.custom_keypoints


def test_fork_to_custom_preserves_every_other_setting():
    cfg = default_config()
    forked = fork_to_custom(cfg)
    assert forked.location == cfg.location
    assert forked.wake == cfg.wake
    assert forked.bedtime == cfg.bedtime
    assert forked.min_kelvin == cfg.min_kelvin
    assert forked.rules == cfg.rules
    assert forked.displays == cfg.displays


# Validation of clock anchor strings
@pytest.mark.parametrize(
    "bad_anchor",
    [
        "25:99",  # hour > 23, minute > 59
        "12:60",  # minute > 59
        "lunchtime",  # not an event name, not HH:MM
        "",  # empty string
        "8",  # no colon
        "8:0:0",  # too many colons
        " 8:00",  # leading whitespace
        "+8:00",  # leading sign
    ],
)
def test_config_to_keypoint_rejects_malformed_clock_anchors(bad_anchor):
    kc = KeypointConfig(anchor=bad_anchor, kelvin=6500)
    with pytest.raises(ValueError) as exc_info:
        config_to_keypoint(kc)
    assert bad_anchor in str(exc_info.value)


def test_config_to_keypoint_accepts_valid_clock_boundaries():
    # Ensure valid boundaries are accepted
    kc_min = KeypointConfig(anchor="00:00", kelvin=6500)
    assert config_to_keypoint(kc_min).anchor == ClockAnchor(0, 0)

    kc_max = KeypointConfig(anchor="23:59", kelvin=6500)
    assert config_to_keypoint(kc_max).anchor == ClockAnchor(23, 59)


# Round-trip with mixed anchor types (clock + event)
def test_mixed_anchor_types_round_trip_through_serialization():
    # This test exercises clock anchors in the serialization round-trip,
    # which the built-in modes (all event-anchored) do not cover.
    kps_config = (
        KeypointConfig(anchor="07:05", kelvin=6500, offset_min=0, easing="smoothstep"),
        KeypointConfig(anchor="sunset", kelvin=3400.0, offset_min=-60, easing="smoothstep"),
        KeypointConfig(anchor="wake", kelvin=5500.0, offset_min=30, easing="smoothstep"),
    )
    cfg = with_keypoints(default_config(), kps_config)
    # Full round-trip through daemon serialization.
    reloaded = load_config(dump_config(cfg))
    assert reloaded.mode == "custom"
    assert reloaded.custom_keypoints == kps_config

    # Also verify that the reverse conversion recovers the original keypoints.
    for original_kc in kps_config:
        kp = config_to_keypoint(original_kc)
        recovered_kc = keypoint_to_config(kp)
        assert recovered_kc == original_kc


BASE = (
    KeypointConfig("wake", 6500.0, 0),
    KeypointConfig("sunset", 3400.0, 60),
    KeypointConfig("22:00", 2700.0, 0),
)


def test_set_kelvin_changes_only_the_target():
    got = set_keypoint_kelvin(BASE, 1, 3000.0, min_kelvin=1200.0, max_kelvin=6500.0)
    assert got[1].kelvin == 3000.0
    assert got[0] == BASE[0] and got[2] == BASE[2]
    assert got[1].anchor == "sunset" and got[1].offset_min == 60


def test_set_kelvin_clamps_to_the_configured_range():
    hot = set_keypoint_kelvin(BASE, 0, 99999.0, min_kelvin=1200.0, max_kelvin=6500.0)
    cold = set_keypoint_kelvin(BASE, 0, 10.0, min_kelvin=1200.0, max_kelvin=6500.0)
    assert hot[0].kelvin == 6500.0
    assert cold[0].kelvin == 1200.0


def test_shift_an_event_anchor_adjusts_the_offset_and_keeps_the_anchor():
    got = shift_keypoint_time(BASE, 1, 30)
    assert got[1].anchor == "sunset"  # still tracks sunset seasonally
    assert got[1].offset_min == 90


def test_shift_an_event_anchor_backwards():
    assert shift_keypoint_time(BASE, 1, -90)[1].offset_min == -30


def test_shift_a_clock_anchor_moves_the_time():
    assert shift_keypoint_time(BASE, 2, 45)[2].anchor == "22:45"


def test_shift_a_clock_anchor_wraps_past_midnight():
    assert shift_keypoint_time(BASE, 2, 150)[2].anchor == "00:30"


def test_shift_a_clock_anchor_wraps_backwards_past_midnight():
    kps = (KeypointConfig("00:20", 2700.0),)
    assert shift_keypoint_time(kps, 0, -30)[0].anchor == "23:50"


def test_shift_by_zero_is_a_no_op():
    assert shift_keypoint_time(BASE, 1, 0) == BASE


def test_set_anchor_switches_a_clock_point_to_an_event():
    got = set_keypoint_anchor(BASE, 2, "bedtime", -30)
    assert got[2].anchor == "bedtime" and got[2].offset_min == -30
    assert got[2].kelvin == BASE[2].kelvin


def test_set_anchor_switches_an_event_point_to_a_clock_and_zeroes_the_offset():
    got = set_keypoint_anchor(BASE, 1, "21:15")
    assert got[1].anchor == "21:15" and got[1].offset_min == 0


def test_insert_places_the_keypoint_at_the_given_index():
    got = insert_keypoint(BASE, 2, minutes=20 * 60 + 30, kelvin=3000.0)
    assert len(got) == 4
    assert got[2] == KeypointConfig("20:30", 3000.0, 0, "smoothstep")
    assert got[0] == BASE[0] and got[1] == BASE[1] and got[3] == BASE[2]


def test_insert_at_the_start_and_at_the_end():
    assert insert_keypoint(BASE, 0, 60, 6500.0)[0].anchor == "01:00"
    assert insert_keypoint(BASE, len(BASE), 60, 6500.0)[-1].anchor == "01:00"


def test_insert_rounds_minutes_to_the_nearest_minute():
    assert insert_keypoint(BASE, 0, 61.6, 6500.0)[0].anchor == "01:02"


def test_insert_wraps_1440_to_midnight():
    assert insert_keypoint(BASE, 0, 1440, 6500.0)[0].anchor == "00:00"


def test_mutations_never_reorder_an_inverted_walk():
    # A walk whose resolved times invert is legal; editing must keep its order,
    # since sorting would interleave phases of the cycle.
    inverted = (
        KeypointConfig("wake", 6500.0),
        KeypointConfig("23:00", 2700.0),
        KeypointConfig("06:00", 2700.0),
        KeypointConfig("sunset", 3400.0),
    )
    anchors = [k.anchor for k in shift_keypoint_time(inverted, 1, 30)]
    assert anchors == ["wake", "23:30", "06:00", "sunset"]
    anchors = [
        k.anchor for k in set_keypoint_kelvin(inverted, 3, 3000, min_kelvin=1200, max_kelvin=6500)
    ]
    assert anchors == ["wake", "23:00", "06:00", "sunset"]


def test_delete_removes_the_target_and_preserves_order():
    got = delete_keypoint(BASE, 1)
    assert [k.anchor for k in got] == ["wake", "22:00"]


def test_delete_refuses_to_empty_the_curve():
    with pytest.raises(ValueError):
        delete_keypoint((KeypointConfig("wake", 6500.0),), 0)


@pytest.mark.parametrize(
    "fn,args",
    [
        (set_keypoint_kelvin, (99, 3000.0)),
        (shift_keypoint_time, (99, 30)),
        (delete_keypoint, (99,)),
    ],
)
def test_an_out_of_range_index_raises(fn, args):
    with pytest.raises(IndexError):
        if fn is set_keypoint_kelvin:
            fn(BASE, args[0], args[1], min_kelvin=1200.0, max_kelvin=6500.0)
        else:
            fn(BASE, *args)


def test_edited_keypoints_survive_the_daemon_validator():
    base_edited = set_keypoint_kelvin(BASE, 0, 6000.0, min_kelvin=1200.0, max_kelvin=6500.0)
    edited = shift_keypoint_time(base_edited, 1, 15)
    cfg = with_keypoints(default_config(), edited)
    assert load_config(dump_config(cfg)).custom_keypoints == edited


R0 = Rule(action="disable", match_fullscreen=True, scope="window_monitor")
R1 = Rule(action="force_day", match_app_glob="org.gimp.*", scope="all")
R2 = Rule(action="fixed", action_kelvin=3000, match_app_glob="*.mpv", scope="DP-2")
RULES = (R0, R1, R2)


def test_add_rule_appends():
    new = Rule(action="disable", match_app_glob="foo")
    assert add_rule(RULES, new) == (R0, R1, R2, new)


def test_add_rule_to_an_empty_list():
    assert add_rule((), R0) == (R0,)


def test_replace_rule_swaps_in_place():
    assert replace_rule(RULES, 1, R2) == (R0, R2, R2)


def test_delete_rule_preserves_the_order_of_the_rest():
    assert delete_rule(RULES, 1) == (R0, R2)


def test_delete_the_only_rule_is_allowed():
    assert delete_rule((R0,), 0) == ()


def test_move_rule_up_and_down():
    assert move_rule(RULES, 2, -1) == (R0, R2, R1)
    assert move_rule(RULES, 0, 1) == (R1, R0, R2)


def test_move_rule_clamps_at_the_ends_and_never_wraps():
    assert move_rule(RULES, 0, -1) == RULES
    assert move_rule(RULES, 2, 1) == RULES
    assert move_rule(RULES, 0, -99) == RULES


def test_move_rule_by_more_than_one():
    assert move_rule(RULES, 0, 2) == (R1, R2, R0)


def test_move_by_zero_is_a_no_op():
    assert move_rule(RULES, 1, 0) == RULES


def test_reordering_changes_which_rule_wins():
    # Rule order matters because it decides which rule wins; checked against the real resolver.
    window = WindowState(app_id="org.gimp.GIMP", fullscreen=True, monitor_connector="DP-2")
    rules = (R0, R1)  # fullscreen-disable first
    assert resolve_rules(window, rules, ["DP-2"])["DP-2"].kind == "disable"
    assert resolve_rules(window, move_rule(rules, 1, -1), ["DP-2"])["DP-2"].kind == "fixed"


def test_replace_rule_out_of_range_raises():
    with pytest.raises(IndexError):
        replace_rule(RULES, 99, R0)


def test_delete_rule_out_of_range_raises():
    with pytest.raises(IndexError):
        delete_rule(RULES, 99)


def test_move_rule_out_of_range_raises():
    with pytest.raises(IndexError):
        move_rule(RULES, 99, 1)


def test_with_rules_replaces_the_config_rules_and_keeps_the_rest():
    cfg = default_config()
    got = with_rules(cfg, RULES)
    assert got.rules == RULES
    assert got.mode == cfg.mode and got.location == cfg.location


def test_edited_rules_survive_the_daemon_validator():
    cfg = with_rules(default_config(), RULES)
    assert load_config(dump_config(cfg)).rules == RULES


# -- rules_panel helper tests ---------------------------------------------


def test_app_choices_sorts_by_name_and_drops_blank_and_own_ids():
    apps = [("mpv", "mpv"), ("org.gimp.GIMP", "GIMP"), (" ", "x"), ("own", "Duskcurve"), ("z", "")]
    assert _app_choices(apps, "own") == [("GIMP", "org.gimp.GIMP"), ("mpv", "mpv"), ("z", "z")]


@pytest.mark.parametrize("app_id", ["Minecraft* 1.21", "a[b]", "what?"])
def test_a_picked_app_matches_only_itself(app_id):
    [(_, app_glob)] = _app_choices([(app_id, "Game")], "own")
    rule = Rule(action="disable", match_app_glob=app_glob)
    assert rule_matches(rule, WindowState(app_id, False, "DP-2"))
    assert not rule_matches(rule, WindowState(app_id + "x", False, "DP-2"))
    assert not rule_matches(rule, WindowState("Minecraft launcher 1.21", False, "DP-2"))


APPS = [
    ("org.jellyfin.JellyfinDesktop.desktop", "org.jellyfin.JellyfinDesktop", "Jellyfin"),
    ("ai.opencode.desktop.desktop", None, "OpenCode"),
    ("codium.desktop", "VSCodium", "VSCodium"),
    ("impostor.desktop", "codium", "Impostor"),
]


@pytest.mark.parametrize(
    ("app_glob", "shown"),
    [
        ("org.jellyfin.JellyfinDesktop", "Jellyfin"),
        ("ai.opencode.desktop", "OpenCode"),
        ("vscodium", "VSCodium"),
        ("codium", "VSCodium"),
        ("org.jellyfin.*", "org.jellyfin.*"),
        ("not-installed", "not-installed"),
    ],
)
def test_summarize_shows_the_app_name(app_glob, shown):
    rule = Rule(action="disable", match_app_glob=app_glob, match_fullscreen=True)
    assert _summarize(rule, 6500.0, _app_names(APPS)).startswith(f"{shown} (fullscreen) →")


def test_summarize_mentions_unfocused():
    rule = Rule(action="disable", match_fullscreen=True, match_unfocused=True)
    assert "even unfocused" in _summarize(rule, 6500.0)


def test_summarize_omits_unfocused_by_default():
    rule = Rule(action="disable", match_fullscreen=True)
    assert "even unfocused" not in _summarize(rule, 6500.0)


def test_validation_rejects_unfocused_without_fullscreen():
    assert _rule_validation_error(None, False, True, "disable", 6500) is not None
    assert _rule_validation_error("mpv", False, True, "disable", 6500) is not None
    assert _rule_validation_error("mpv", True, True, "disable", 6500) is None


def test_validation_still_rejects_a_universal_match():
    assert _rule_validation_error(None, False, False, "disable", 6500) is not None


def test_validation_still_rejects_a_non_positive_fixed_kelvin():
    assert _rule_validation_error("mpv", False, False, "fixed", 0) is not None


def test_winning_indices_accounts_for_unfocused_windows():
    rules = (
        Rule(
            action="disable",
            match_fullscreen=True,
            match_unfocused=True,
            scope="window_monitor",
        ),
    )
    winners = _winning_indices(
        rules, None, ("DP-2", "HDMI-1"), 6500.0, (WindowState("mpv", True, "DP-2"),)
    )
    assert winners == {"DP-2": 0}


def test_winning_indices_returns_empty_without_a_focused_window():
    rules = (Rule(action="disable", match_fullscreen=True, scope="all"),)
    assert _winning_indices(rules, None, ("DP-2",), 6500.0) == {}


def test_window_states_falls_back_to_the_single_window_field():
    status = Status(
        mode="day",
        paused=False,
        displays=(),
        window=WindowStatus("mpv", True, "DP-2"),
    )
    focused, unfocused = _window_states(status)
    assert focused == WindowState("mpv", True, "DP-2")
    assert unfocused == ()


def test_window_states_splits_focused_from_unfocused_windows():
    status = Status(
        mode="day",
        paused=False,
        displays=(),
        window=None,
        windows=(
            WindowStatus("mpv", True, "DP-2", focused=False),
            WindowStatus("Gimp", True, "HDMI-1", focused=True),
        ),
    )
    focused, unfocused = _window_states(status)
    assert focused == WindowState("Gimp", True, "HDMI-1")
    assert unfocused == (WindowState("mpv", True, "DP-2"),)


def test_window_states_handles_no_status():
    assert _window_states(None) == (None, ())


def test_winning_indices_credits_the_focused_rule_that_actually_wins():
    # The panel attributes a display to a rule by evaluating rule prefixes. An
    # early unfocused rule claims the display within its own prefix, but in the
    # full rule set a later focused rule wins it; the badge must name that rule.
    unfocused_rule = Rule(
        action="disable", match_fullscreen=True, match_unfocused=True, scope="window_monitor"
    )
    gimp_rule = Rule(action="force_day", match_app_glob="gimp", scope="all")
    rules = (unfocused_rule, gimp_rule)
    connectors = ("DP-2", "HDMI-1")

    focused = WindowState("gimp", False, "HDMI-1")
    unfocused = (WindowState("mpv", True, "DP-2"),)

    # What the daemon actually does with the full rule set:
    actions = resolve_rules(focused, rules, connectors, 6500.0, unfocused)
    assert actions["DP-2"].kind == "fixed"  # gimp_rule, scope "all", won it

    winners = _winning_indices(rules, focused, connectors, 6500.0, unfocused)
    assert winners == {"DP-2": 1, "HDMI-1": 1}
