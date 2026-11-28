"""End-to-end smoketest.

Starts a kernel in a tempdir, opens a bridge subprocess, drives MCP JSON-RPC
over its stdio, verifies responses. Grows phase-by-phase alongside the
implementation.

Usage:  uv run tests/smoketest.py [--phase N | --phases 1-5,17]
"""

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Ensure tests/ is on sys.path so phase modules can `from harness import ...`
sys.path.insert(0, str(Path(__file__).resolve().parent))
# Isolate the gist registry from the real ~/.config/repld one. This has to
# precede the phase imports: `gists._REGISTRY_PATH` is bound at import time,
# and the in-process phases reach it through this very interpreter.
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="repld-smoketest-config-")
# `paths.STATE_PROJECTS_DIR` is bound at import, so the durable discovery cache
# of every test project lands here instead of the developer's ~/.local/state.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="repld-smoketest-state-")
# Read once at `repld.loopguard` import, in this process and every kernel it spawns.
os.environ.setdefault("REPLD_LOOP_GUARD", "raise")

from harness import Kernel, ThrowawayChrome, old_only
from phases.browser import (
    phase_6,
    phase_6_actionability,
    phase_6_aria_ref_roundtrip,
    phase_6_auth_live,
    phase_6_auth_log_bounded,
    phase_6_auth_policy,
    phase_6_auto_attach_owner,
    phase_6_captcha,
    phase_6_capture_filter,
    phase_6_claim_routing,
    phase_6_click_arrival,
    phase_6_click_point,
    phase_6_click_receipt,
    phase_6_click_round_trips,
    phase_6_connect_race,
    phase_6_connect_url,
    phase_6_crash_mid_action,
    phase_6_dead_pool_failover,
    phase_6_dead_pool_listing,
    phase_6_dialog,
    phase_6_dialog_policy,
    phase_6_download_routing,
    phase_6_download_tab_closed,
    phase_6_downloads,
    phase_6_endless_stream,
    phase_6_engine_reinjection,
    phase_6_engine_world_tiers,
    phase_6_every_tab_fusion,
    phase_6_filechooser,
    phase_6_filechooser_policy,
    phase_6_har_redirects,
    phase_6_hover_and_drag,
    phase_6_injected_source_provenance,
    phase_6_input_visibility_guard,
    phase_6_is_recoverable_cdp_error,
    phase_6_key_native_activation,
    phase_6_label_and_reattach,
    phase_6_lease_open_skip,
    phase_6_like_escaping,
    phase_6_navigate_target_info_sync,
    phase_6_navigated_error,
    phase_6_nested_frame_resolve,
    phase_6_observation_diff,
    phase_6_offloop_writes,
    phase_6_oopif_crash,
    phase_6_open_new_window,
    phase_6_owned_tab_action_routing,
    phase_6_pattern_owner_liveness,
    phase_6_pending_clear_reconnect,
    phase_6_pill_gate_withdrawn,
    phase_6_plan_click,
    phase_6_png_resize,
    phase_6_react_controlled_input,
    phase_6_ready_classification,
    phase_6_reattach_binding,
    phase_6_reattach_no_duplicate_session,
    phase_6_reconnect_push,
    phase_6_renderer_busy,
    phase_6_request_compaction,
    phase_6_same_process_iframe_ax,
    phase_6_scoped_lease,
    phase_6_screencast,
    phase_6_seed_screenshot_offloop,
    phase_6_seeded_tree,
    phase_6_select_option,
    phase_6_select_type_filter,
    phase_6_selector_translation,
    phase_6_session_gone,
    phase_6_set_files_hidden,
    phase_6_shadow_dom_selectors,
    phase_6_since_time_base,
    phase_6_stale_context_retry,
    phase_6_store_rotation,
    phase_6_strict_violation,
    phase_6_tab_affinity,
    phase_6_tab_close,
    phase_6_tab_lifecycle_pushes,
    phase_6_tab_mode,
    phase_6_tab_owner,
    phase_6_teardown_clears_pending,
    phase_6_tools_and_gists,
    phase_6_type_round_trips,
    phase_6_url_redial,
    phase_6_viewport_param,
)
from phases.channels import (
    phase_4,
    phase_4_push_kind_args,
    phase_4b_pregate,
    phase_4c_claude_sessions,
    phase_4d_channel_spill,
    phase_4e_exclude_and_current_session_id,
    phase_4f_meta_augmenter,
    phase_4g_owed_push,
)
from phases.core import (
    phase_3,
    phase_3_argv_and_registry,
    phase_3_code_mode,
    phase_3_front,
    phase_3_own_group_signal,
    phase_3_patch_targets,
    phase_3_registered_connection,
    phase_3_task_spawns,
)
from phases.dashboard import phase_14_dashboard
from phases.defer import phase_7_defer
from phases.every import phase_10_every
from phases.gates import phase_17_gates
from phases.gist_tools import phase_9_gist_tools
from phases.headless import phase_15_ephemeral_bridge, phase_15_headless
from phases.links import phase_12_gist_links
from phases.live_claude import phase_20_live_claude
from phases.lockfile import (
    phase_5,
    phase_5_boot_failure,
    phase_5_evict,
    phase_5_init,
    phase_5_orphans,
    phase_5_permissions,
    phase_5_pid_strangers,
    phase_5_proc_start,
    phase_5_project_sweep,
    phase_5_search_dir,
    phase_5_spawn_reaps,
    phase_5_sweep,
    phase_5_zombie,
)
from phases.peers import phase_19_peers
from phases.pure import phase_2_pure
from phases.resources import (
    phase_8_doc_surfaces,
    phase_8_gist_resources,
    phase_8_help_resources,
    phase_8_site_signatures,
)
from phases.sessions import phase_13_sessions
from phases.shutdown import phase_11_shutdown
from phases.tasks_cli import phase_18_tasks_cli
from phases.venv import phase_16_venv_binding

PHASES = {
    2: lambda k: phase_2_pure(),
    3: lambda k: (
        phase_3(k),
        phase_3_front(k),
        phase_3_registered_connection(k),
        phase_3_code_mode(k),
        phase_3_argv_and_registry(k),
        phase_3_patch_targets(k),
        phase_3_task_spawns(k),
        phase_3_own_group_signal(k),
    ),
    4: lambda k: (
        phase_4(k),
        old_only(phase_4b_pregate, k),
        phase_4_push_kind_args(k),
        phase_4c_claude_sessions(k),
        phase_4d_channel_spill(k),
        phase_4e_exclude_and_current_session_id(k),
        phase_4f_meta_augmenter(k),
        old_only(phase_4g_owed_push, k),
    ),
    5: lambda k: (
        phase_5(k),
        phase_5_init(k),
        phase_5_boot_failure(k),
        phase_5_permissions(k),
        phase_5_zombie(k),
        phase_5_proc_start(k),
        phase_5_pid_strangers(k),
        phase_5_spawn_reaps(k),
        phase_5_evict(k),
        phase_5_orphans(k),
        phase_5_sweep(k),
        phase_5_project_sweep(k),
        phase_5_search_dir(k),
    ),
    6: lambda k: (
        phase_6_png_resize(k),
        phase_6_ready_classification(k),
        phase_6_capture_filter(k),
        phase_6_offloop_writes(k),
        phase_6_store_rotation(k),
        phase_6_connect_race(k),
        phase_6_dead_pool_failover(k),
        phase_6_lease_open_skip(k),
        phase_6_dead_pool_listing(k),
        phase_6_reattach_binding(k),
        phase_6_is_recoverable_cdp_error(k),
        phase_6_pending_clear_reconnect(k),
        phase_6_reattach_no_duplicate_session(k),
        phase_6_pattern_owner_liveness(k),
        phase_6_navigate_target_info_sync(k),
        phase_6_selector_translation(k),
        phase_6_dialog_policy(k),
        phase_6_auth_policy(k),
        phase_6_filechooser_policy(k),
        phase_6_request_compaction(k),
        phase_6_injected_source_provenance(k),
        phase_6_engine_world_tiers(k),
        phase_6_same_process_iframe_ax(k),
        phase_6_nested_frame_resolve(k),
        phase_6_stale_context_retry(k),
        phase_6_navigated_error(k),
        phase_6_input_visibility_guard(k),
        phase_6_key_native_activation(k),
        phase_6_since_time_base(k),
        phase_6_har_redirects(k),
        phase_6_like_escaping(k),
        phase_6_tools_and_gists(k),
        phase_6(k),
        phase_6_label_and_reattach(k),
        phase_6_tab_affinity(k),
        phase_6_tab_close(k),
        phase_6_shadow_dom_selectors(k),
        phase_6_strict_violation(k),
        phase_6_click_receipt(k),
        phase_6_click_round_trips(k),
        phase_6_type_round_trips(k),
        phase_6_renderer_busy(k),
        phase_6_captcha(k),
        phase_6_dialog(k),
        phase_6_filechooser(k),
        phase_6_downloads(k),
        phase_6_tab_mode(k),
        phase_6_tab_owner(k),
        phase_6_claim_routing(k),
        phase_6_owned_tab_action_routing(k),
        phase_6_auth_live(k),
        phase_6_auto_attach_owner(k),
        phase_6_set_files_hidden(k),
        phase_6_crash_mid_action(k),
        phase_6_endless_stream(k),
        phase_6_open_new_window(k),
        phase_6_download_tab_closed(k),
        phase_6_download_routing(k),
        phase_6_reconnect_push(k),
        phase_6_screencast(k),
        phase_6_tab_lifecycle_pushes(k),
        phase_6_oopif_crash(k),
        phase_6_click_arrival(k),
        phase_6_click_point(k),
        phase_6_plan_click(k),
        phase_6_connect_url(k),
        phase_6_session_gone(k),
        phase_6_url_redial(k),
        phase_6_scoped_lease(k),
        phase_6_actionability(k),
        phase_6_react_controlled_input(k),
        phase_6_select_option(k),
        phase_6_select_type_filter(k),
        phase_6_aria_ref_roundtrip(k),
        phase_6_engine_reinjection(k),
        phase_6_viewport_param(k),
        phase_6_observation_diff(k),
        phase_6_seeded_tree(k),
        phase_6_seed_screenshot_offloop(k),
        phase_6_auth_log_bounded(k),
        phase_6_teardown_clears_pending(k),
        phase_6_hover_and_drag(k),
        phase_6_every_tab_fusion(k),
        phase_6_pill_gate_withdrawn(k),
    ),
    7: phase_7_defer,
    8: lambda k: (
        phase_8_doc_surfaces(k),
        phase_8_site_signatures(k),
        phase_8_help_resources(k),
        phase_8_gist_resources(k),
    ),
    9: phase_9_gist_tools,
    10: phase_10_every,
    11: phase_11_shutdown,
    12: phase_12_gist_links,
    13: phase_13_sessions,
    14: phase_14_dashboard,
    15: lambda k: (phase_15_headless(k), phase_15_ephemeral_bridge(k)),
    16: phase_16_venv_binding,
    17: phase_17_gates,
    18: phase_18_tasks_cli,
    19: phase_19_peers,
    20: phase_20_live_claude,
}


def parse_phases(spec: str) -> set[int]:
    """The phase numbers a `--phases` spec names: comma-separated numbers and
    `A-B` ranges, each a registered phase."""
    chosen: set[int] = set()
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        chosen.update(range(int(lo), int(hi or lo) + 1))
    # Phase 1 is the kernel boot every run performs; it has no entry.
    chosen.discard(1)
    unknown = chosen - set(PHASES)
    if unknown:
        raise SystemExit(f"--phases: unknown phase(s) {sorted(unknown)}")
    return chosen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--phase",
        type=int,
        default=3,
        help="highest phase to run (ceiling: 20; 20 spends API money, so it runs only when named or when --phase reaches it)",
    )
    ap.add_argument(
        "--phases",
        metavar="SET",
        help="explicit phase set, e.g. 1-5,17; overrides --phase. Later phases"
        " run on a fresh kernel either way, but one that assumes an earlier"
        " phase's state is a bug in the phase, not in this flag",
    )
    ap.add_argument(
        "--only",
        metavar="NAME",
        help="run just this function from tests/phases/browser.py on its own Chrome",
    )
    ap.add_argument(
        "--repeat", type=int, default=1, help="with --only: run it N times (flake hunt)"
    )
    ap.add_argument(
        "--mcp2",
        action="store_true",
        help="run every Bridge on the 2026-07-28 front (`repld.front`); gone at the flip",
    )
    args = ap.parse_args()
    if args.mcp2:
        import harness

        harness.MCP2 = True
    selected = (
        parse_phases(args.phases)
        if args.phases
        else {p for p in PHASES if p <= args.phase}
    )

    tmp = Path(tempfile.mkdtemp(prefix="repld-smoketest-"))
    kernel = None
    chrome = None
    try:
        # Isolated from the developer's own debug Chrome (and every other
        # repld kernel attached to it) — set before Kernel() spawns, since
        # the kernel subprocess only reads REPLD_CHROME_PORT from the
        # environment it inherits at launch. Skipped below phase 6, which is
        # the only phase that touches a browser at all.
        if 6 in selected or args.only:
            chrome = ThrowawayChrome()
            if chrome.start():
                os.environ["REPLD_CHROME_PORT"] = str(chrome.port)
                print(f"== throwaway chrome on port {chrome.port} ==")
            else:
                print(
                    "FAIL: phase 6 needs a Chrome that starts;"
                    " leave 6 out with --phases",
                    file=sys.stderr,
                )
                return 1

        print(f"== kernel cwd: {tmp} ==")
        kernel = Kernel(tmp)
        if args.only:
            from phases import browser as browser_phases

            for i in range(args.repeat):
                getattr(browser_phases, args.only)(kernel)
                print(f"== {args.only} run {i + 1}/{args.repeat} ok ==")
            return 0
        for p in sorted(selected):
            print(f"== phase {p} ==")
            PHASES[p](kernel)
        print("== all phases passed ==")
        return 0
    except Exception as e:
        print(f"FAIL: {e}", file=sys.stderr)
        import traceback as tb

        tb.print_exc()
        if kernel is not None:
            try:
                log = kernel.stderr_log.read_text()
                print(f"--- kernel stderr ---\n{log}", file=sys.stderr)
            except Exception:
                pass
        return 1
    finally:
        if kernel is not None:
            kernel.stop()
        if chrome is not None:
            chrome.stop()
        # Runtime state lives outside the project dir now — clean up both.
        from harness import runtime_dir_for

        shutil.rmtree(runtime_dir_for(tmp), ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(os.environ["XDG_CONFIG_HOME"], ignore_errors=True)
        shutil.rmtree(os.environ["XDG_STATE_HOME"], ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
