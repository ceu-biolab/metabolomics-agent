import re
from pathlib import Path

import numpy as np
import pandas as pd

from .models import StudyConfig


def summarize_metadata(metadata: pd.DataFrame, config: StudyConfig) -> dict:
    """Bounded metadata aggregates; identifier values and sample rows stay local."""
    columns = {}
    identifiers = {config.sample_column, config.pair_column}
    values_by_column = {config.sample_column: metadata.index.to_series(),
                       **{name: metadata[name] for name in metadata}}
    for name, values in values_by_column.items():
        label = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        is_identifier = name in identifiers or label in {
            "sample", "patient", "subject", "donor", "participant",
        } or label.endswith(("_id", "_identifier"))
        observed = values.dropna()
        entry = {"dtype": str(values.dtype), "missing": int(values.isna().sum()),
                 "unique": int(observed.nunique())}
        if is_identifier:
            entry.update(role="identifier", values_status="withheld_identifier")
        elif entry["unique"] <= 8 and all(len(str(value)) <= 80 for value in observed.unique()):
            entry["value_counts"] = {str(value): int(count)
                                     for value, count in observed.value_counts().items() if count}
        else:
            entry["values_status"] = "withheld_high_cardinality_or_long_labels"
            if pd.api.types.is_numeric_dtype(values):
                finite = observed[np.isfinite(observed)]
                if len(finite):
                    entry.update(min=float(finite.min()), max=float(finite.max()))
        columns[name] = entry
    summary = {"samples": len(metadata), "columns": columns}
    if config.design == "paired":
        counts = metadata.groupby([config.pair_column, config.group_column]).size().unstack(
            fill_value=0).reindex(columns=config.group_order, fill_value=0)
        complete = (counts == 1).all(axis=1)
        summary["pairing"] = {"pair_column": config.pair_column, "pairs": len(counts),
                              "complete_pairs": int(complete.sum()),
                              "exactly_one_sample_per_group": bool(complete.all())}
    return summary


def read_table(path: Path, string_columns=()) -> pd.DataFrame:
    dtypes = {c: str for c in string_columns if c}
    if path.suffix.lower() == ".xlsx":
        return pd.read_excel(path, dtype=dtypes)
    if path.suffix.lower() not in {".csv", ".tsv"}:
        raise ValueError("Use CSV, TSV, or XLSX input files.")
    return pd.read_csv(path, sep="\t" if path.suffix.lower() == ".tsv" else ",", dtype=dtypes)


def load_study(config: StudyConfig, base_dir: Path):
    path = (base_dir / config.data_path).resolve()
    sid, group = config.sample_column, config.group_column
    string_columns = [sid, group, config.pair_column, config.batch_column]
    table = read_table(path, string_columns)
    if sid not in table:
        raise ValueError(f"Data must contain sample ID column {sid!r}.")
    if table[sid].isna().any() or table[sid].duplicated().any():
        raise ValueError("Data sample IDs must be present and unique.")
    table[sid] = table[sid].astype(str)
    if table[sid].duplicated().any():
        raise ValueError("Sample IDs collide after conversion to strings.")
    input_paths = [path]
    if config.metadata_path:
        meta_path = (base_dir / config.metadata_path).resolve()
        meta = read_table(meta_path, string_columns)
        input_paths.append(meta_path)
        if sid not in meta or meta[sid].isna().any() or meta[sid].duplicated().any():
            raise ValueError("Metadata must have present, unique sample IDs.")
        meta[sid] = meta[sid].astype(str)
        if meta[sid].duplicated().any() or set(table[sid]) != set(meta[sid]):
            raise ValueError("Data and metadata must have exactly matching sample IDs.")
        overlap = (set(table.columns) & set(meta.columns)) - {sid}
        if overlap:
            raise ValueError(f"Ambiguous columns present in data and metadata: {sorted(overlap)}")
        table = table.merge(meta, on=sid, validate="one_to_one", sort=False)
        metadata_columns = set(meta.columns)
    else:
        metadata_columns = set()
    metadata_columns |= {sid, group, *config.metadata_columns}
    metadata_columns.update(c for c in [config.pair_column, config.batch_column] if c)
    absent = metadata_columns - set(table.columns)
    if absent:
        raise ValueError(f"Missing metadata columns: {sorted(absent)}")
    if table[group].isna().any():
        raise ValueError("Group labels cannot be missing.")
    table[group] = table[group].astype(str)
    features = config.feature_columns or [c for c in table if c not in metadata_columns]
    if len(features) != len(set(features)):
        raise ValueError("Feature columns must be unique.")
    if not features or set(features) - set(table.columns) or set(features) & metadata_columns:
        raise ValueError("Feature columns must exist and exclude metadata columns.")
    if config.feature_columns is None:
        nonnumeric = [c for c in features if not pd.api.types.is_numeric_dtype(table[c])]
        if nonnumeric:
            raise ValueError(f"Declare non-feature columns as metadata_columns: {nonnumeric}")
    numeric = table[features].apply(pd.to_numeric, errors="raise").astype(float)
    if np.isinf(numeric.to_numpy()).any():
        raise ValueError("Infinite feature values are not supported; correct the input.")
    if (numeric < 0).any().any():
        raise ValueError("Inputs must be nonnegative concentrations/intensities, before log/scaling.")
    if set(config.group_order) - set(table[group]):
        raise ValueError("Every selected group must exist in the input.")
    selected = table[group].isin(config.group_order)
    excluded_groups = table.loc[~selected, group].value_counts().to_dict()
    metadata = table.loc[selected, sorted(metadata_columns)].set_index(sid)
    values = numeric.loc[selected].copy()
    values.index = metadata.index
    for label in config.group_order:
        minimum = 1 if config.analysis_scope == "descriptive" else 3
        if (metadata[group] == label).sum() < minimum:
            raise ValueError(f"Group {label!r} needs at least three samples for this prototype.")
    if config.design == "paired":
        if metadata[config.pair_column].isna().any():
            raise ValueError("Pair IDs cannot be missing.")
        counts = metadata.groupby([config.pair_column, group]).size().unstack(fill_value=0)
        if counts.shape[1] != 2 or not (counts == 1).all().all():
            raise ValueError("Each pair must have exactly one observation in each compared group.")
    return values, metadata, excluded_groups, input_paths
