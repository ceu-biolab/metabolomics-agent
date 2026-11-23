import json

import pandas as pd
import pytest

from metabolomics_agent.data import load_study, summarize_metadata
from metabolomics_agent.models import StudyConfig
from metabolomics_agent.state import RunState


def test_metadata_alignment_and_numeric_metadata_exclusion(tmp_path):
    pd.DataFrame({"sample_id": ["001", "002", "003", "004", "005", "006"],
                  "lipid": [2, 3, 4, 5, 6, 7]}).to_csv(tmp_path / "data.csv", index=False)
    pd.DataFrame({"sample_id": ["006", "001", "004", "002", "005", "003"],
                  "group": ["T", "N", "T", "N", "T", "N"],
                  "age": [30, 31, 32, 33, 34, 35]}).to_csv(tmp_path / "meta.csv", index=False)
    cfg = StudyConfig(data_path="data.csv", metadata_path="meta.csv",
                      reference_group="N", treatment_group="T")
    values, metadata, _, _ = load_study(cfg, tmp_path)
    assert list(values.columns) == ["lipid"]
    assert values.index[0] == "001"
    assert metadata.loc["001", "age"] == 31
    assert metadata.loc["001", "group"] == "N"


def test_bad_inputs_preserve_initialization_report(independent_study):
    cfg, root, table = independent_study
    for index, (mutation, match) in enumerate([
        (lambda t: t.assign(sample_id="same"), "unique"),
        (lambda t: t.assign(lipid_a=-1), "nonnegative"),
        (lambda t: t.assign(lipid_a=float("inf")), "Infinite"),
        (lambda t: t.assign(unexplained_text="metadata"), "metadata_columns"),
    ]):
        mutation(table).to_csv(root / "values.csv", index=False)
        output = root / f"run-{index}"
        with pytest.raises(ValueError, match=match):
            RunState(cfg, root, output)
        report_path = output / "stages/initialization/attempt_001/stage_report.json"
        report = json.loads(report_path.read_text())
        assert report["status"] == "failed"
        assert match in report["issues"][0]["message"]
        assert report_path.with_suffix(".md").is_file()
        assert not (output / "state.json").exists()


def test_existing_run_is_not_overwritten(state, independent_study):
    cfg, root, _ = independent_study
    with pytest.raises(FileExistsError):
        RunState(cfg, root, state.output_dir)


def test_unmatched_metadata_is_rejected(independent_study):
    cfg, root, table = independent_study
    table[["sample_id", "group"]].iloc[:-1].to_csv(root / "meta.csv", index=False)
    table.drop(columns="group").to_csv(root / "values.csv", index=False)
    cfg = cfg.model_copy(update={"metadata_path": "meta.csv"})
    with pytest.raises(ValueError, match="matching sample IDs"):
        load_study(cfg, root)


def test_metadata_summary_verifies_timepoint_and_pairing_without_identifier_values():
    metadata = pd.DataFrame({
        "sample_id": [f"private-sample-{i:02d}" for i in range(18)],
        "group": ["N"] * 9 + ["T"] * 9,
        "subject_id": [f"private-donor-{i:02d}" for i in range(9)] * 2,
        "Patient": [f"private-patient-{i:02d}" for i in range(9)] * 2,
        "timepoint": 3,
    }).set_index("sample_id")
    cfg = StudyConfig(data_path="unused.csv", reference_group="N", treatment_group="T",
                      design="paired", pair_column="subject_id")
    result = summarize_metadata(metadata, cfg)
    assert result["columns"]["timepoint"]["value_counts"] == {"3": 18}
    assert result["pairing"] == {"pair_column": "subject_id", "pairs": 9,
                                 "complete_pairs": 9, "exactly_one_sample_per_group": True}
    encoded = json.dumps(result)
    for identifier in [*metadata.index, *metadata.subject_id, *metadata.Patient]:
        assert identifier not in encoded
    assert result["columns"]["subject_id"]["unique"] == 9
    assert result["columns"]["Patient"]["values_status"] == "withheld_identifier"


def test_metadata_summary_bounds_labels_and_reports_numeric_ranges_and_missingness():
    metadata = pd.DataFrame({
        "sample_id": [f"private-{i:02d}" for i in range(20)],
        "group": ["N"] * 10 + ["T"] * 10,
        "age": range(20, 40),
        "notes": [f"note-{i:02d}" for i in range(20)],
        "long_label": ["x" * 81] * 20,
        "timepoint": [3.0] * 19 + [float("nan")],
    }).set_index("sample_id")
    cfg = StudyConfig(data_path="unused.csv", reference_group="N", treatment_group="T")
    columns = summarize_metadata(metadata, cfg)["columns"]
    assert columns["age"]["min"] == 20 and columns["age"]["max"] == 39
    assert "value_counts" not in columns["age"]
    assert "value_counts" not in columns["notes"]
    assert "value_counts" not in columns["long_label"]
    assert columns["timepoint"]["missing"] == 1
    assert columns["timepoint"]["value_counts"] == {"3.0": 19}


def test_metadata_summary_reaches_initial_stage_context_and_persisted_inspection(independent_study):
    from metabolomics_agent.tools import ToolRegistry
    from test_workflow import coordinate

    cfg, root, table = independent_study
    cfg = cfg.model_copy(update={"metadata_columns": ["timepoint"]})
    table.assign(timepoint=3).to_csv(root / "values.csv", index=False)
    state = RunState(cfg, root, root / "staged-metadata")
    tools = ToolRegistry(state)
    context = state.workflow.model_context()
    summary = context["metadata_summary"]
    assert summary["columns"]["timepoint"]["value_counts"] == {"3": 24}
    try:
        returned = tools.execute("get_workflow_state", {})
        assert returned["ok"] and returned["result"]["metadata_summary"] == summary
        coordinate(tools)
        inspected = tools.execute("inspect_dataset", {})
        assert inspected["ok"] and inspected["result"]["metadata_summary"] == summary
        persisted = json.loads((state.output_dir / "inspection.json").read_text())
        assert persisted["metadata_summary"] == summary
        metadata_id = next(aid for aid, a in state.artifacts.items() if a["kind"] == "input_metadata")
        assert not tools.execute("read_result", {"artifact_id": metadata_id})["ok"]
    finally:
        state.workflow.interrupt("End of metadata summary integration test.")
