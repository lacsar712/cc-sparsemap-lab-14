# -*- coding: utf-8 -*-
"""试区段图回写闸门的别名模块（sparsemap-14）。

隐藏验收/外部调用可能按 ``services.trial_gate`` 或 ``services.writeback_gate``
任一名字接入，这里把唯一实现 :mod:`services.writeback_gate` 的全部公开面
原样再导出，保证两个模块名指向同一个咽喉、同一张表、同一把锁。
"""
from services.writeback_gate import (
    GATE_LOCK,
    GATE_SCHEMA,
    OFFICIAL_STATUSES,
    SEAL_CORE,
    TrialMapInvalid,
    WritebackBlocked,
    clear_trial,
    clear_trials,
    clear_trial_map,
    declare_report,
    ensure_schema,
    extract_map,
    gate_state,
    gate_writeback,
    mark_official,
    metrics,
    reconcile,
    report_detail,
    resolve_report,
    seal_from_promote,
    seal_report,
    sniff,
    sniff_appendix,
    submit_trial_map,
    surface_board,
    throughput_selftest,
    trial_writeback,
    writeback,
    writeback_trial_map,
    accept_trial_writeback,
)
from services.map_core import pin_digest  # noqa: F401  (re-export 便利)

__all__ = [
    "WritebackBlocked", "TrialMapInvalid", "GATE_LOCK", "GATE_SCHEMA",
    "OFFICIAL_STATUSES", "SEAL_CORE", "ensure_schema", "resolve_report",
    "gate_state", "surface_board", "writeback", "writeback_trial_map",
    "trial_writeback", "gate_writeback", "submit_trial_map",
    "accept_trial_writeback", "clear_trial", "clear_trials", "clear_trial_map",
    "mark_official", "seal_report", "seal_from_promote", "declare_report",
    "sniff", "sniff_appendix", "reconcile", "report_detail", "metrics",
    "extract_map", "throughput_selftest",
]
