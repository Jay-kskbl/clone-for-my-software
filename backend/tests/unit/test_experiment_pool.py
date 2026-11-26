"""T25a：候选池（pool）、检查（pool --check）、收进 qrels（collect）。

运行目录由真实的 run_queries 生成（检索函数是假的），保证读的是 run 命令实际写出的格式。
这里用的都是合成的小数据，只验证工具本身。
"""

import csv
import io
import json
from pathlib import Path

import pytest

from app.modules.experiments import SearchResult, load_dataset, run_queries
from app.modules.experiments import __main__ as cli
from app.modules.experiments.__main__ import main
from app.modules.experiments.config import ExperimentConfig
from app.modules.experiments.pool import (
    POOL_COLUMNS,
    PoolError,
    collect,
    compute_pool,
    theme_of,
    write_pool,
)
from app.modules.experiments.runner import RankedDocument

MANIFEST = (
    "file_id,path,type,source,notes\n"
    "f1,办公/a.pdf,pdf,自建,\n"
    "f2,动物/b.jpg,image,自拍,无字\n"
    "f3,动物/c.jpg,image,自拍,无字\n"
    "f4,办公/d.docx,docx,自建,\n"
    "f5,动物/e.pdf,pdf,自建,\n"
    "f6,top.png,image,自拍,无字\n"
)
QUERIES = (
    "query_id\ttype\ttext\n"
    "t1\ttext\t报销标准\n"
    "v1\tvisual\t草地上的黑狗\n"
    "m1\tmixed\t动物照片和介绍\n"
)
QRELS = "query_id\tfile_id\tgrade\nt1\tf1\t3\n"
NOTES = (
    "query_id\tref_files\ttarget\tthemes\tnotes\n"
    "t1\tf1\tbody\t\t\n"
    "v1\tf2\tvisual\t动物\t\n"
    "m1\tf2、f5\tvisual\t动物\t\n"
)
# document_id → file_id；"dX" 不属于数据集
DOC_TO_FILE = {f"d{i}": f"f{i}" for i in range(1, 7)}


def make_root(tmp_path: Path, *, queries=QUERIES, qrels=QRELS, notes=NOTES) -> Path:
    root = tmp_path / "experiments"
    (root / "datasets").mkdir(parents=True)
    (root / "qrels").mkdir()
    (root / "datasets" / "manifest.csv").write_text(MANIFEST, encoding="utf-8")
    (root / "queries.tsv").write_text(queries, encoding="utf-8")
    (root / "qrels" / "known_items.tsv").write_text(qrels, encoding="utf-8")
    if notes is not None:
        (root / "annotation").mkdir()
        (root / "annotation" / "query_notes.tsv").write_text(notes, encoding="utf-8")
    return root


def make_run(
    root: Path,
    directory: str,
    answers: dict[str, list[str]],
    *,
    name: str = "B3",
    top_k: int = 20,
    repeats: int = 1,
    complete: bool = True,
    answers_by_repetition: list[dict[str, list[str]]] | None = None,
) -> Path:
    """用真实的 run_queries 生成一次运行，按 cmd_run 的方式写 config.json 和 results.jsonl。"""
    config = ExperimentConfig(
        name=name, channels={"meta": True, "text": True, "image": True}, top_k=top_k, ks=[1]
    )
    dataset = load_dataset(root, check_files=False)
    calls = {"n": 0}

    def search(text: str) -> SearchResult:
        repetition = calls["n"] // len(dataset.queries)
        calls["n"] += 1
        table = answers_by_repetition[repetition] if answers_by_repetition else answers
        return SearchResult(
            ranking=[
                RankedDocument(document_id=d, score=1.0, channels=[]) for d in table.get(text, [])
            ],
            took_ms=1,
            channel_status={"meta": "ok", "text": "ok", "image": "ok"},
        )

    result = run_queries(config, dataset, DOC_TO_FILE, search, repeats=repeats)
    run_dir = root / "runs" / directory
    run_dir.mkdir(parents=True)
    full_config = {
        "experiment": config.model_dump(mode="json"),
        "repeats": repeats,
        "started_at": "2026-12-12T00:00:00+00:00",
        "complete": complete and result.complete,
    }
    (run_dir / "config.json").write_text(json.dumps(full_config), encoding="utf-8")
    with (run_dir / "results.jsonl").open("w", encoding="utf-8") as f:
        for record in result.records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return run_dir


ANSWERS_B2 = {
    "报销标准": ["d1", "d4", "dX"],
    "草地上的黑狗": ["d5"],
    "动物照片和介绍": ["d5", "d4"],
}
ANSWERS_B3 = {"报销标准": ["d4", "d1"], "草地上的黑狗": ["d2", "d6"], "动物照片和介绍": ["d2"]}


def read_pool_csv(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


# ---- 待判的对 ----


def test_pool_is_the_union_of_every_runs_top_depth_minus_judged_pairs(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "20261212T01_B2_aaa", ANSWERS_B2, name="B2")
    make_run(root, "20261212T02_B3_bbb", ANSWERS_B3, name="B3")

    _, result = compute_pool(root, ["20261212*"])

    # (t1, f1) 已在 qrels 里；dX 不属于数据集，跳过
    assert result.pending == [
        ("m1", "f2"),
        ("m1", "f4"),
        ("m1", "f5"),
        ("t1", "f4"),
        ("v1", "f2"),
        ("v1", "f5"),
        ("v1", "f6"),
    ]
    assert result.already_judged == 1
    assert result.entries_outside_dataset == 1
    assert result.pending_by_type == {"text": 1, "visual": 3, "mixed": 3}
    # B3 的 5 对里 (t1, f1) 已判过
    assert result.pending_by_run == {"20261212T01_B2_aaa": 4, "20261212T02_B3_bbb": 4}


def test_only_the_top_depth_of_each_ranking_enters_the_pool(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", {"报销标准": ["d1", "d4", "d5"]}, top_k=20)

    _, result = compute_pool(root, ["r1"], depth=2)

    assert result.pending == [("t1", "f4")]


def test_grade_zero_counts_as_judged(tmp_path):
    root = make_root(tmp_path, qrels=QRELS + "t1\tf4\t0\n")
    make_run(root, "r1", {"报销标准": ["d1", "d4"]})

    _, result = compute_pool(root, ["r1"])

    assert result.pending == []
    assert result.already_judged == 2


def test_repetitions_are_merged_and_disagreements_are_counted(tmp_path):
    root = make_root(tmp_path)
    make_run(
        root,
        "r1",
        {},
        repeats=2,
        answers_by_repetition=[{"报销标准": ["d4"]}, {"报销标准": ["d5"]}],
    )

    _, result = compute_pool(root, ["r1"])

    assert result.pending == [("t1", "f4"), ("t1", "f5")]
    assert result.inconsistent_repeats == 1


def test_theme_images_add_every_image_of_the_theme_for_visual_and_mixed_only(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", {"报销标准": ["d4"]})

    _, plain = compute_pool(root, ["r1"])
    _, themed = compute_pool(root, ["r1"], theme_images=True)

    assert plain.pending == [("t1", "f4")]
    # 动物主题的图片是 f2、f3；f5 是同主题的 PDF，不加；f6 没有主题；文字型 t1 不补
    assert themed.pending == [("m1", "f2"), ("m1", "f3"), ("t1", "f4"), ("v1", "f2"), ("v1", "f3")]
    assert themed.pending_theme == 4
    assert themed.pending_theme_only == 4


def test_theme_is_the_first_directory_of_the_path():
    assert theme_of("动物/b.jpg") == "动物"
    assert theme_of("动物/小狗/b.jpg") == "动物"
    assert theme_of("动物\\b.jpg") == "动物"
    assert theme_of("top.png") is None


# ---- 盲判与输出 ----


def test_pool_csv_is_blind_sorted_and_round_trips(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3)
    dataset, result = compute_pool(root, ["r1"])

    csv_path, meta_path = write_pool(root, "pool-01", dataset, result)

    assert csv_path.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM：表格软件打开中文不乱码
    rows = read_pool_csv(csv_path)
    assert tuple(rows[0]) == POOL_COLUMNS
    assert rows[1:] == [
        ["m1", "mixed", "动物照片和介绍", "f2", "动物/b.jpg", "", ""],
        ["t1", "text", "报销标准", "f4", "办公/d.docx", "", ""],
        ["v1", "visual", "草地上的黑狗", "f2", "动物/b.jpg", "", ""],
        ["v1", "visual", "草地上的黑狗", "f6", "top.png", "", ""],
    ]
    # 不带名次和配置名
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "B3" not in text and "rank" not in text
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["pending_pairs"] == 4
    assert meta["depth"] == 20
    assert [r["directory"] for r in meta["runs"]] == ["r1"]
    assert meta["already_judged_pairs"] == 1


def test_theme_pairs_cannot_be_told_apart_from_pooled_pairs(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", {"草地上的黑狗": ["d2"]})
    dataset, result = compute_pool(root, ["r1"], theme_images=True)

    csv_path, _ = write_pool(root, "pool-01", dataset, result)

    rows = {(r[0], r[3]): r for r in read_pool_csv(csv_path)[1:]}
    pooled, from_theme = rows[("v1", "f2")], rows[("v1", "f3")]
    assert pooled[4:] == ["动物/b.jpg", "", ""] and from_theme[4:] == ["动物/c.jpg", "", ""]
    assert len(pooled) == len(from_theme) == len(POOL_COLUMNS)


def test_existing_files_are_never_overwritten(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3)
    dataset, result = compute_pool(root, ["r1"])
    write_pool(root, "pool-01", dataset, result)
    before = (root / "annotation" / "pool-01.csv").read_bytes()

    with pytest.raises(PoolError, match="已存在"):
        write_pool(root, "pool-01", dataset, result)

    assert (root / "annotation" / "pool-01.csv").read_bytes() == before


@pytest.mark.parametrize("name", ["pool-01.csv", "../x", "a b", ""])
def test_bad_names_are_rejected(tmp_path, name):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3)
    dataset, result = compute_pool(root, ["r1"])

    with pytest.raises(PoolError, match="--name"):
        write_pool(root, name, dataset, result)


# ---- 运行目录的检查 ----


def problems_of(root: Path, patterns: list[str], **kwargs) -> list[str]:
    with pytest.raises(PoolError) as info:
        compute_pool(root, patterns, **kwargs)
    return info.value.problems


def test_incomplete_runs_are_refused_unless_allowed(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3, complete=False)

    assert any("不完整" in p for p in problems_of(root, ["r1"]))
    _, result = compute_pool(root, ["r1"], allow_incomplete=True)
    assert result.pending


def test_failed_searches_are_skipped_when_incomplete_runs_are_allowed(tmp_path):
    root = make_root(tmp_path)
    run_dir = make_run(root, "r1", ANSWERS_B3, complete=False)
    lines = (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    failed = json.loads(lines[0])
    for key in ("ranking", "metrics", "took_ms"):
        failed.pop(key, None)
    failed.update(ok=False, error="检索服务暂时不可用")
    lines[0] = json.dumps(failed, ensure_ascii=False)
    (run_dir / "results.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    _, result = compute_pool(root, ["r1"], allow_incomplete=True)

    assert result.failed_searches == 1
    assert all(q != failed["query_id"] for q, _ in result.pending)


def test_shallow_runs_are_refused(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3, top_k=10)

    assert any("少于深度 20" in p for p in problems_of(root, ["r1"]))
    _, result = compute_pool(root, ["r1"], depth=10)
    assert result.pending


def test_runs_must_match_the_current_queries_and_manifest(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", {"报销标准": ["d4"]})
    # 运行之后：t1 改了字，加了 t2，删了 m1
    (root / "queries.tsv").write_text(
        "query_id\ttype\ttext\nt1\ttext\t报销的标准\nt2\ttext\t差旅\nv1\tvisual\t草地上的黑狗\n",
        encoding="utf-8",
    )

    problems = problems_of(root, ["r1"])

    assert any("缺少 1 条查询" in p and "t2" in p for p in problems)
    assert any("不在 queries.tsv 里" in p and "m1" in p for p in problems)
    assert any("文字和 queries.tsv 不一致" in p and "t1" in p for p in problems)


def test_files_missing_from_the_manifest_are_reported(tmp_path):
    root = make_root(tmp_path)
    run_dir = make_run(root, "r1", {"报销标准": ["d4"]})
    text = (run_dir / "results.jsonl").read_text(encoding="utf-8")
    (run_dir / "results.jsonl").write_text(text.replace('"f4"', '"f99"'), encoding="utf-8")

    assert any("f99" in p and "manifest.csv" in p for p in problems_of(root, ["r1"]))


def test_all_run_problems_are_reported_at_once(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3, complete=False, top_k=5)
    (root / "runs" / "r2").mkdir()

    problems = problems_of(root, ["r1", "r2", "nothing*"])

    assert any("r1" in p and "不完整" in p for p in problems)
    assert any("r1" in p and "少于深度" in p for p in problems)
    assert any("r2" in p and "config.json" in p for p in problems)
    assert any("nothing*" in p and "没有匹配" in p for p in problems)


def test_malformed_results_are_reported_with_the_line_number(tmp_path):
    root = make_root(tmp_path)
    run_dir = make_run(root, "r1", ANSWERS_B3)
    with (run_dir / "results.jsonl").open("a", encoding="utf-8") as f:
        f.write("{不是 JSON\n")

    assert any("第 4 行" in p and "格式不对" in p for p in problems_of(root, ["r1"]))


@pytest.mark.parametrize("pattern", ["../runs/r1", "runs\\r1", ".."])
def test_runs_are_names_inside_the_runs_directory(tmp_path, pattern):
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3)

    assert any("不要带路径" in p for p in problems_of(root, [pattern]))


def test_glob_patterns_are_expanded_without_duplicates(tmp_path):
    root = make_root(tmp_path)
    make_run(root, "20261212T01_B2", ANSWERS_B2, name="B2")
    make_run(root, "20261213T01_B3", ANSWERS_B3)

    _, result = compute_pool(root, ["2026121*", "20261212T01_B2"])

    assert [run.directory for run in result.runs] == ["20261212T01_B2", "20261213T01_B3"]


# ---- 查询备注里的主题 ----


def test_theme_notes_are_checked(tmp_path):
    notes = "query_id\tref_files\ttarget\tthemes\tnotes\nv1\tf2\tvisual\t植物\t\nq9\t\t\t动物\t\n"
    root = make_root(tmp_path, notes=notes)
    make_run(root, "r1", ANSWERS_B3)

    problems = problems_of(root, ["r1"], theme_images=True)

    assert any("植物" in p for p in problems)
    assert any("q9" in p and "queries.tsv" in p for p in problems)
    assert any("m1" in p and "没有写 themes" in p for p in problems)


def test_theme_notes_file_is_required_only_with_theme_images(tmp_path):
    root = make_root(tmp_path, notes=None)
    make_run(root, "r1", ANSWERS_B3)

    compute_pool(root, ["r1"])
    assert any("query_notes.tsv" in p for p in problems_of(root, ["r1"], theme_images=True))


def test_several_themes_can_be_listed(tmp_path):
    notes = "query_id\tref_files\ttarget\tthemes\tnotes\nv1\t\t\t动物、办公\t\nm1\t\t\t动物\t\n"
    root = make_root(tmp_path, notes=notes)
    make_run(root, "r1", {})

    _, result = compute_pool(root, ["r1"], theme_images=True)

    # 办公主题没有图片，只补进动物主题的 f2、f3
    assert result.pending == [("m1", "f2"), ("m1", "f3"), ("v1", "f2"), ("v1", "f3")]


# ---- collect ----


def fill(root: Path, name: str, grades: dict[tuple[str, str], str], *, encoding="utf-8-sig"):
    """模拟 Barry 在表格软件里填 grade 列。"""
    path = root / "annotation" / f"{name}.csv"
    rows = read_pool_csv(path)
    index = rows[0].index("grade")
    for row in rows[1:]:
        row[index] = grades.get((row[0], row[3]), row[index])
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerows(rows)
    path.write_bytes(buffer.getvalue().encode(encoding))


def pooled_root(tmp_path: Path) -> Path:
    root = make_root(tmp_path)
    make_run(root, "r1", ANSWERS_B3)
    dataset, result = compute_pool(root, ["r1"])
    write_pool(root, "pool-01", dataset, result)
    return root


def test_collect_writes_filled_rows_and_skips_blank_ones(tmp_path):
    root = pooled_root(tmp_path)
    fill(root, "pool-01", {("t1", "f4"): "1", ("v1", "f2"): "3", ("v1", "f6"): "0"})

    result = collect(root, "pool-01")

    assert result.written == 3 and result.blank == 1
    assert (root / "qrels" / "pool-01.tsv").read_text(encoding="utf-8") == (
        "query_id\tfile_id\tgrade\nt1\tf4\t1\nv1\tf2\t3\nv1\tf6\t0\n"
    )
    dataset = load_dataset(root, check_files=False)
    assert dataset.qrels["v1"] == {"f2": 3, "f6": 0}
    # 下一次 pool 只剩没填的那一对
    _, again = compute_pool(root, ["r1"])
    assert again.pending == [("m1", "f2")]


@pytest.mark.parametrize("grade", ["2.0", "2.00"])
def test_spreadsheet_style_integers_are_accepted(tmp_path, grade):
    root = pooled_root(tmp_path)
    fill(root, "pool-01", {("t1", "f4"): grade})

    assert collect(root, "pool-01").written == 1
    assert load_dataset(root, check_files=False).qrels["t1"]["f4"] == 2


@pytest.mark.parametrize("grade", ["2.5", "高", "4", "-1"])
def test_bad_grades_stop_everything(tmp_path, grade):
    root = pooled_root(tmp_path)
    fill(root, "pool-01", {("t1", "f4"): "1", ("v1", "f2"): grade})

    with pytest.raises(PoolError, match="grade"):
        collect(root, "pool-01")

    assert sorted(p.name for p in (root / "qrels").iterdir()) == ["known_items.tsv"]


def test_unknown_ids_and_contradictions_are_reported_together(tmp_path):
    root = pooled_root(tmp_path)
    path = root / "annotation" / "pool-01.csv"
    with path.open("a", encoding="utf-8", newline="") as f:
        f.write("q9,text,x,f2,p,1,\r\n")  # 不存在的查询
        f.write("v1,visual,x,f99,p,1,\r\n")  # 不存在的文件
        f.write("t1,text,x,f1,p,2,\r\n")  # qrels 里已标为 3
        f.write("t1,text,x,f4,p,1,\r\n")
        f.write("t1,text,x,f4,p,2,\r\n")  # 同一份列表里前后矛盾

    with pytest.raises(PoolError) as info:
        collect(root, "pool-01")

    problems = info.value.problems
    assert any("q9" in p for p in problems)
    assert any("f99" in p for p in problems)
    assert any("已标为 3" in p for p in problems)
    assert any("前面标为 1" in p for p in problems)
    assert not (root / "qrels" / "pool-01.tsv").exists()


def test_rows_matching_existing_judgements_are_skipped(tmp_path):
    root = pooled_root(tmp_path)
    path = root / "annotation" / "pool-01.csv"
    with path.open("a", encoding="utf-8", newline="") as f:
        f.write("t1,text,x,f1,p,3,\r\n")
    fill(root, "pool-01", {("t1", "f4"): "2"})

    result = collect(root, "pool-01")

    assert result.written == 1 and result.already_judged == 1


def test_columns_can_be_reordered_and_extra_columns_are_ignored(tmp_path):
    root = make_root(tmp_path)
    (root / "annotation" / "pool-01.csv").write_text(
        "备注,grade,file_id,query_id,query\n看过原图,2,f2,v1,被表格软件改过的文字\n",
        encoding="utf-8-sig",
    )

    assert collect(root, "pool-01").written == 1
    assert load_dataset(root, check_files=False).qrels["v1"] == {"f2": 2}


def test_gbk_files_get_a_save_as_hint(tmp_path):
    root = pooled_root(tmp_path)
    fill(root, "pool-01", {("t1", "f4"): "1"}, encoding="gbk")

    with pytest.raises(PoolError, match="CSV UTF-8"):
        collect(root, "pool-01")


def test_collect_never_overwrites_and_needs_the_list(tmp_path):
    root = pooled_root(tmp_path)
    (root / "qrels" / "pool-01.tsv").write_text("query_id\tfile_id\tgrade\n", encoding="utf-8")

    with pytest.raises(PoolError, match="已存在"):
        collect(root, "pool-01")
    with pytest.raises(PoolError, match="不存在"):
        collect(root, "pool-02")


def test_nothing_filled_writes_nothing(tmp_path):
    root = pooled_root(tmp_path)

    result = collect(root, "pool-01")

    assert result.path is None and result.written == 0 and result.blank == 4
    assert not (root / "qrels" / "pool-01.tsv").exists()


def test_missing_columns_are_reported(tmp_path):
    root = make_root(tmp_path)
    (root / "annotation" / "pool-01.csv").write_text("query_id,file_id\nv1,f2\n", encoding="utf-8")

    with pytest.raises(PoolError, match="grade"):
        collect(root, "pool-01")


# ---- 命令行 ----


@pytest.fixture
def no_settings(monkeypatch):
    """pool、collect 不读 .env、不连数据库：一旦调用就让测试失败。"""

    def forbidden(*args, **kwargs):
        raise AssertionError("pool、collect 不应读取配置或连接数据库")

    monkeypatch.setattr(cli, "load_settings", forbidden)
    monkeypatch.setattr(cli, "make_engine", forbidden)


def test_cli_pool_check_and_collect_round_trip(tmp_path, capsys, no_settings):
    root = make_root(tmp_path)
    make_run(root, "20261212T01_B3", ANSWERS_B3)
    base = ["--root", str(root)]

    assert main([*base, "pool", "--runs", "2026*", "--check"]) == 2
    assert "还有 4 对没判" in capsys.readouterr().out

    assert main([*base, "pool", "--runs", "2026*", "--name", "pool-01"]) == 0
    assert "待判 4 对" in capsys.readouterr().out
    fill(
        root,
        "pool-01",
        {("m1", "f2"): "2", ("t1", "f4"): "1", ("v1", "f2"): "3", ("v1", "f6"): "0"},
    )

    assert main([*base, "collect", "--name", "pool-01"]) == 0
    assert "4 对" in capsys.readouterr().out
    assert main([*base, "pool", "--runs", "2026*", "--check"]) == 0
    assert "全部判过" in capsys.readouterr().out
    assert main([*base, "pool", "--runs", "2026*", "--name", "pool-02"]) == 0
    assert not (root / "annotation" / "pool-02.csv").exists()


def test_cli_reports_problems_with_exit_code_1(tmp_path, capsys, no_settings):
    root = make_root(tmp_path)

    assert main(["--root", str(root), "pool", "--runs", "missing", "--check"]) == 1
    assert "没有匹配" in capsys.readouterr().err
    assert main(["--root", str(root), "collect", "--name", "pool-01"]) == 1
    assert "不存在" in capsys.readouterr().err


def test_cli_rejects_a_bad_name_before_reading_runs(tmp_path, capsys, no_settings):
    root = make_root(tmp_path)

    assert main(["--root", str(root), "pool", "--runs", "missing", "--name", "a.csv"]) == 1
    err = capsys.readouterr().err
    assert "--name" in err and "没有匹配" not in err


@pytest.mark.parametrize(
    "argv",
    [
        ["pool", "--runs", "r1"],
        ["pool", "--runs", "r1", "--check", "--name", "pool-01"],
        ["pool", "--runs", "r1", "--check", "--depth", "0"],
    ],
)
def test_cli_argument_errors(tmp_path, argv, no_settings):
    with pytest.raises(SystemExit) as info:
        main(["--root", str(make_root(tmp_path)), *argv])
    assert info.value.code == 2
