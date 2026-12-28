"""Code metadata: every event describes its codes, the public dictionary is pinned, the sources are
decoded with their declared encodings, and a synthetic build writes valid, described MEDS code
metadata."""

import io
import json
import re
from pathlib import Path

import polars as pl
import pyarrow.parquet as pq
import yaml
from conftest import DICTIONARY_COLUMNS, NUMERICITEMS
from meds import CodeMetadataSchema

from AUMCdb_MEDS import MESSY_CFG

CFG = yaml.safe_load(MESSY_CFG.read_text())
NOT_TABLES = {"sources", "etl", "_defaults"}
DICTIONARY_PREFIX = "dictionary"
# AmsterdamUMC's OMOP concept dictionary: the documented unit of items recorded as `Geen` or `None`.
OMOP_DICTIONARY_PREFIX = "omop_dictionary"
# Parents the ETL emits: only the dictionary's own item-level codes. Other vocabulary tagging
# (e.g. OMOP Gender) is left to suMEDS (`sumeds_rules.yaml`, tests/test_sumeds_rules.py).
OMOP_PARENT = re.compile(r"^(LOINC|ATC|SNOMED)//[^/]+$")


def _events():
    for table, body in CFG.items():
        if table in NOT_TABLES:
            continue
        for name, event in body.items():
            if name != "_table":
                yield table, name, event


def test_every_event_describes_its_codes():
    undescribed = [
        f"{table}/{name}"
        for table, name, event in _events()
        if not any(
            "description" in block for block in event.get("_metadata", {}).values()
        )
    ]
    assert not undescribed, undescribed


def test_dictionary_source_is_pinned():
    (entry,) = CFG["sources"]["common"]
    legacy, omop = entry["urls"]
    for url, path, prefix in (
        (legacy, "dictionary/legacy/dictionary", DICTIONARY_PREFIX),
        (omop, "dictionary/dictionary", OMOP_DICTIONARY_PREFIX),
    ):
        assert re.search(
            rf"/AmsterdamUMC/AmsterdamUMCdb/[0-9a-f]{{40}}/amsterdamumcdb/{path}\.csv$",
            url["url"],
        ), url["url"]
        assert re.fullmatch(r"[0-9a-f]{64}", url["sha256"])
        assert url["rel_path"] == f"{prefix}.csv"
    # Both files come from the same commit.
    assert legacy["url"].split("/")[5] == omop["url"].split("/")[5]


def test_only_numericitems_join_the_documented_unit():
    """The OMOP concept dictionary is joined only by numericitems, on the itemid plus the literal
    `AUMC Numeric Unit`, so only those rows join (at most one per itemid: no event is duplicated),
    and it gives only their unit; no `_metadata` block reads it."""
    joins = {
        table: body["_table"]["joins"][OMOP_DICTIONARY_PREFIX]
        for table, body in CFG.items()
        if table not in NOT_TABLES
        and OMOP_DICTIONARY_PREFIX in body.get("_table", {}).get("joins", {})
    }
    assert set(joins) == {"numericitems"}
    join = joins["numericitems"]
    assert join["right_on"] == ["source_code", "source_vocabulary_id"]
    assert join["cols"] == ["concept_code"]
    cols = CFG["numericitems"]["_table"]["cols"]
    itemid, vocabulary = join["left_on"]
    assert cols[itemid] == "($itemid)::str"
    assert cols[vocabulary] == "'AUMC Numeric Unit'"
    assert not [
        f"{table}/{name}"
        for table, name, event in _events()
        if OMOP_DICTIONARY_PREFIX in event.get("_metadata", {})
    ]


def test_dictionary_blocks_are_scoped_to_their_table():
    n_blocks = 0
    for table, name, event in _events():
        block = event.get("_metadata", {}).get(DICTIONARY_PREFIX)
        if block is None:
            continue
        n_blocks += 1
        assert block["item"] == "$item", f"{table}/{name}"
        referenced = set(re.findall(r"\$(\w+)", " ".join(map(str, block.values()))))
        assert referenced <= set(DICTIONARY_COLUMNS), (
            f"{table}/{name}",
            referenced - set(DICTIONARY_COLUMNS),
        )
        for out in ("description", "parent_codes"):
            assert block[out].endswith(f'if $table == "{table}"'), (
                f"{table}/{name}.{out}"
            )
    assert n_blocks == 10


def test_only_dictionary_blocks_add_parent_codes():
    """The ETL's parents come from AmsterdamUMC's dictionary; suMEDS adds the Gender tags."""
    with_parents = {
        f"{table}/{name}"
        for table, name, event in _events()
        for prefix, block in event.get("_metadata", {}).items()
        if "parent_codes" in block and prefix != DICTIONARY_PREFIX
    }
    assert not with_parents, with_parents


def test_every_source_declares_its_encoding():
    """MEDS-Extract >= 0.8 decodes event and `_metadata` csv sources with `etl.encoding`, and
    detects the codec of any source it does not list. Every source is declared: the data tables
    as Windows-1252, the dictionary as UTF-8."""
    encoding = CFG["etl"]["encoding"]
    tables = {table for table in CFG if table not in NOT_TABLES}
    assert set(encoding) == tables | {DICTIONARY_PREFIX, OMOP_DICTIONARY_PREFIX}
    assert {encoding[table] for table in tables} == {"cp1252"}
    assert encoding[DICTIONARY_PREFIX] == "utf8"
    assert encoding[OMOP_DICTIONARY_PREFIX] == "utf8"


def test_sources_are_decoded_with_their_declared_encodings(codes: pl.DataFrame):
    """Non-ASCII item names, units and values of the cp1252 tables survive, and the UTF-8
    dictionary (with its byte-order mark) still joins on them and keeps its own non-ASCII text."""
    rows = {row["code"]: row for row in codes.to_dicts()}
    assert {
        "MEASURE//Synthetische temperatuur//°C",
        "MEASURE//Synthetisch bewustzijn//0//Geïrriteerd",
        "DRUG//DOSE//Synthetische injecties//Synthetisch vaatmiddel//µg",
    } <= set(rows)
    weight = rows["MEASURE//Patiëntgewicht//kg"]
    assert weight["description"].startswith(
        "patient weight (synthetic) (Patiëntgewicht): "
    )
    assert "itemid 9003, category Synthetische metingen µ°)" in weight["description"]
    # The dictionary's LOINC parent, then its unit-free stem (`link_single_units`).
    assert weight["parent_codes"] == ["LOINC//29463-7", "MEASURE//Patiëntgewicht"]


def test_synthetic_build_writes_described_valid_code_metadata(meds_output: Path):
    table = pq.read_table(meds_output / "metadata" / "codes.parquet")
    CodeMetadataSchema.validate(
        table
    )  # as read from disk: string / list<string>, not large_string
    codes = pl.from_arrow(table)
    assert codes["description"].str.contains("\n").not_().all(), (
        "descriptions from two blocks merged"
    )
    parents = pl.Series(
        [p for ps in codes["parent_codes"].to_list() if ps for p in ps], dtype=pl.String
    )
    # Besides vocabulary references, the only parents are in-dataset: the code without the unit,
    # given to every code that ends in its unit (test_unit_siblings_get_their_stem_as_parent_and_row).
    in_dataset = parents.is_in(codes["code"].implode())
    assert parents.filter(~in_dataset).str.contains(OMOP_PARENT.pattern).all(), (
        parents.to_list()
    )
    for code, ps in zip(
        codes["code"].to_list(), codes["parent_codes"].to_list(), strict=True
    ):
        in_dataset_parents = [p for p in ps or [] if p in set(codes["code"])]
        assert len(in_dataset_parents) <= 1, code
        assert all(code.startswith(f"{p}//") for p in in_dataset_parents), code
    assert "DRUG//DOSE//Synthetische injecties//Synthetisch vaatmiddel" in set(parents)
    assert parents.str.starts_with("SNOMED//").any()

    # Every admissions code is described from its own components.
    admissions = codes.filter(
        pl.col("code").str.contains(
            r"^(MEDS_BIRTH|MEDS_DEATH|GENDER|ICU_|WEIGHT_|HEIGHT_)"
        )
    )
    assert admissions.height > 0 and admissions["description"].null_count() == 0

    # Every item event gets descriptions, from its own table's dictionary rows only.
    for table_name, name, event in _events():
        if DICTIONARY_PREFIX not in event.get("_metadata", {}):
            continue
        described = codes.filter(pl.col("code_template") == event["code"])[
            "description"
        ]
        assert described.len() > 0, f"{table_name}/{name}: no code described"
        assert described.str.contains(f"AmsterdamUMCdb {table_name} itemid").all(), (
            f"{table_name}/{name}"
        )


def test_numeric_codes_carry_their_unit(codes: pl.DataFrame):
    """Every code with a numeric value gets the unit of its own rows as `unit` metadata: as recorded
    (`unit_source_value`), the same value as the code's last component (both stripped of surrounding
    whitespace; the code says `UNK` where there is none); in `unit`, written in UCUM by suMEDS's
    `sumeds_normalize_units`. The placeholders `Geen` and `None` are no unit: in their place the
    code ends in the unit the OMOP concept dictionary documents for its item, or in `UNK`."""
    # MEDS-Extract (>= 0.9) writes it as one String per code.
    assert codes.schema["unit"] == pl.String
    units = dict(zip(codes["code"], codes["unit"].to_list(), strict=True))
    recorded = dict(
        zip(codes["code"], codes["unit_source_value"].to_list(), strict=True)
    )
    # code -> (unit in UCUM, unit as recorded)
    expected = {
        "MEASURE//Synthetische temperatuur//°C": ("Cel", "°C"),
        "MEASURE//Synthetische hartslag///min": ("/min", "/min"),
        "DRUG//DOSE//Synthetische injecties//Synthetisch vaatmiddel//µg": ("ug", "µg"),
        "DRUG//RATE//Synthetische infusen//Synthetisch infuus//ml/uur": (
            "mL/h",
            "ml/uur",
        ),
        # Recorded as `Geen`, with the unit documented for the item; as `None`, for an item without
        # one.
        "MEASURE//Synthetische saturatie//%": ("%", "%"),
        "MEASURE//Synthetische score//UNK": (None, None),
    }
    for code, unit in expected.items():
        assert (units[code], recorded[code]) == unit, code
    numeric = codes.filter(
        (
            pl.col("code").str.starts_with("DRUG//RATE//")
            | pl.col("code").str.starts_with("DRUG//DOSE//")
            | pl.col("code_template").str.contains("_value_unit", literal=True)
        )
        & pl.col("code_template").is_not_null()  # stem rows have no template
    )
    assert numeric.height == 11
    for code, unit in zip(
        numeric["code"], numeric["unit_source_value"].to_list(), strict=True
    ):
        # The unit is stripped in both; a code whose unit is missing or blank ends in `UNK`.
        assert code.endswith(f"//{unit or 'UNK'}"), code
    # Codes without a numeric value have no unit.
    assert units["MEASURE//Synthetisch bewustzijn//0//Alert"] is None
    assert (
        units["DRUG//START//Synthetische injecties//Synthetisch vaatmiddel//Nieuwe zak"]
        is None
    )
    assert units["MEDS_BIRTH"] is None
    # No code keeps a placeholder unit.
    assert not codes.filter(pl.col("code").str.contains(r"//(Geen|None)$")).height
    # The blank dose unit gives an `UNK` code without a unit, not a code ending in whitespace.
    assert units["DRUG//DOSE//Synthetische infusen//Synthetisch infuus//UNK"] is None
    assert not codes.filter(pl.col("code").str.contains(r"(\s|//)$")).height


def test_unit_siblings_get_their_stem_as_parent_and_row(codes: pl.DataFrame):
    """Two dose codes of one drug that differ only in their unit share the code without the unit as
    parent, and that code gets a row: no unit, the description and vocabulary parents they share."""
    rows = {row["code"]: row for row in codes.iter_rows(named=True)}
    stem = "DRUG//DOSE//Synthetische injecties//Synthetisch vaatmiddel"
    siblings = [f"{stem}//µg", f"{stem}//mg"]
    for code in siblings:
        assert rows[code]["parent_codes"][-1] == stem, code
    assert rows[stem]["unit"] is None
    assert rows[stem]["description"] == rows[siblings[0]]["description"]
    assert rows[stem]["description"] == rows[siblings[1]]["description"]
    vocabulary = [p for p in rows[siblings[0]]["parent_codes"] if p != stem]
    assert (rows[stem]["parent_codes"] or []) == vocabulary
    # A unit-suffixed code without a sibling gets its stem too (`link_single_units`).
    rate = "DRUG//RATE//Synthetische infusen//Synthetisch infuus"
    assert rows[rate]["unit"] is None
    assert rows[f"{rate}//ml/uur"]["parent_codes"][-1] == rate


def test_events_carry_their_icu_admission(meds_output: Path, events: pl.DataFrame):
    """Every event but the patient-level ones carries its `admissionid` as `icustay_id`."""
    metadata = json.loads((meds_output / "metadata" / "dataset.json").read_text())
    assert metadata["raw_source_id_columns"] == ["icustay_id"]
    patient_level = pl.col("code").is_in(["MEDS_BIRTH", "MEDS_DEATH"]) | pl.col(
        "code"
    ).str.starts_with("GENDER//")
    assert events.filter(patient_level)["icustay_id"].is_null().all()
    stays = events.filter(~patient_level)
    assert stays["icustay_id"].is_not_null().all()
    # Patient 1's two admissions stay apart; every item table maps back to its admission.
    assert set(
        stays.filter(pl.col("subject_id") == 1)["icustay_id"].unique().to_list()
    ) == {11, 12}
    assert set(stays["icustay_id"].unique().to_list()) == {11, 12, 21, 31, 41, 51}
    processes = stays.filter(pl.col("code").str.starts_with("PROCESS//"))
    assert dict(zip(processes["subject_id"], processes["icustay_id"], strict=True)) == {
        1: 11,
        2: 21,
    }


def test_results_from_before_a_later_admission_are_dropped(events: pl.DataFrame):
    """The release gives an admission results from before it. For a second admission (12) they would tell, during
    the first stay, that the patient comes back: numeric, list and free-text results are dropped, a result at
    the admission itself stays, and so does the first stay's own copy. A first admission (41) keeps them."""
    lab = events.filter(
        pl.col("code").str.contains("natrium|Synthetische kweek|Synthetische uitslag")
    )
    assert lab.filter(pl.col("subject_id") == 1).sort("time").select(
        "icustay_id", "code", "numeric_value"
    ).rows() == [
        (11, "MEASURE//Synthetisch natrium//mmol/l", 141.0),
        (12, "MEASURE//Synthetisch natrium//mmol/l", 137.0),
    ]
    admitted = events.filter(pl.col("code").str.starts_with("ICU_ADMISSION//")).select(
        "icustay_id", admitted="time"
    )
    before = events.join(admitted, on="icustay_id").filter(
        pl.col("time") < pl.col("admitted")
    )
    assert before.select("icustay_id", "numeric_value").rows() == [(41, 133.0)]


def test_padded_units_give_the_stripped_code(events: pl.DataFrame):
    """The fixture pads some units (` °C `, `/min `, `ml/uur `): those rows share the code of the
    unpadded unit, and a blank dose unit gives `…//UNK`."""
    counts = dict(events["code"].value_counts().iter_rows())
    assert counts["MEASURE//Synthetische hartslag///min"] == 3
    assert counts["MEASURE//Synthetische temperatuur//°C"] == 2
    assert (
        counts["DRUG//RATE//Synthetische injecties//Synthetisch vaatmiddel//ml/uur"]
        == 2
    )
    assert counts["DRUG//DOSE//Synthetische infusen//Synthetisch infuus//UNK"] == 1
    assert not events.filter(pl.col("code").str.contains(r"(\s|//)$")).height


def test_placeholder_units_give_the_documented_unit_or_unk(events: pl.DataFrame):
    """Rows recorded with the placeholder unit `Geen` or `None` get a code ending in the unit the OMOP
    concept dictionary documents for the item, or in `UNK`. The join adds no row: every numericitems
    row but the dropped ones (`-1899`, and the two of admission 12 from before it) is one event. The dictionary's unit for an item with a recorded
    unit (the heart rate's `/min`) and its rows of other source vocabularies change nothing."""
    raw = pl.read_csv(io.StringIO(NUMERICITEMS), infer_schema_length=None)
    # Only numericitems give `MEASURE` events with a numeric value (every fixture row has one).
    measures = events.filter(
        pl.col("code").str.starts_with("MEASURE//")
        & pl.col("numeric_value").is_not_null()
    )
    early = (pl.col("admissionid") == 12) & (pl.col("measuredat") < 2592000000)
    assert raw.filter(early).height == 2
    kept = raw.filter((pl.col("measuredat") != -1899) & ~early)
    assert measures.height == kept.height
    counts = dict(measures["code"].value_counts().iter_rows())
    assert counts["MEASURE//Synthetische saturatie//%"] == 2
    assert counts["MEASURE//Synthetische score//UNK"] == 1
    assert counts["MEASURE//Synthetische hartslag///min"] == 3
    assert not events.filter(pl.col("code").str.contains(r"//(Geen|None)$")).height
