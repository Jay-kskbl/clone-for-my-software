"""M12：候选池与标注（DEVPLAN T25a；T25 方案 §4.2，计划见 docs/T25a-候选池工具实现计划.md）。

    pool     把若干次运行里每条查询前 depth 名的文件合在一起（TREC 的 pooling），
             可再加上视觉型、混合型查询所在主题下的全部图片，去掉已经判过的，得到待判列表；
             check 模式只数还有多少对没判
    collect  把填好等级的待判列表转成 qrels/<名字>.tsv

只读写 experiments/ 下的文件，不碰数据库和网络。

盲判：待判列表按 query_id、file_id 排序，不带名次和配置名，
也不区分是候选池找到的还是按主题补进来的，免得判的时候不自觉地偏向某个方案。
"""

import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from app.modules.experiments.dataset import (
    MAX_GRADE,
    QREL_COLUMNS,
    QUERY_TYPES,
    Dataset,
    DatasetError,
    _rows,
    load_dataset,
)

DEFAULT_DEPTH = 20
POOL_COLUMNS = ("query_id", "query_type", "query", "file_id", "path", "grade", "note")
# collect 只按列名读这三列；其余列（含 Barry 自己加的）都不读
COLLECT_COLUMNS = ("query_id", "file_id", "grade")
QUERY_NOTES_COLUMNS = ("query_id", "ref_files", "target", "themes", "notes")
# 按主题补判图片只针对这两类查询：它们的相关文件里有只能靠画面找到的图片（T25 方案 §3.2）
THEME_QUERY_TYPES = ("visual", "mixed")
# 列表名会出现在文件名里；不允许点号，免得写成 pool-01.csv 之后变成 pool-01.csv.csv
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_GLOB_CHARS = set("*?[")
_THEME_SEPARATORS = re.compile(r"[、,，;；]")
_GRADE_PATTERN = re.compile(r"^\d+(?:\.0+)?$")
EXAMPLES_SHOWN = 10

Pair = tuple[str, str]  # (query_id, file_id)


class PoolError(Exception):
    """运行目录、查询备注或待判列表有问题。problems 里写明是哪个文件、哪一行。"""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class LoadedRun:
    directory: str
    config_name: str
    started_at: str | None
    complete: bool
    top_k: int | None
    repeats: int | None
    # query_id → 每次重复的排名（file_id，数据集外的文件为 None）；检索失败的那次没有排名
    rankings: dict[str, list[list[str | None]]]
    # query_id → 这次运行时的查询文字
    query_texts: dict[str, str]
    failed_searches: int

    def summary(self) -> dict[str, Any]:
        return {
            "directory": self.directory,
            "config": self.config_name,
            "started_at": self.started_at,
            "complete": self.complete,
            "top_k": self.top_k,
            "repeats": self.repeats,
            "failed_searches": self.failed_searches,
        }


@dataclass
class PoolResult:
    runs: list[LoadedRun]
    depth: int
    theme_images: bool
    allow_incomplete: bool
    # 还没判过的对，按 query_id、file_id 排序
    pending: list[Pair] = field(default_factory=list)
    # 运行目录 → 这次运行前 depth 名里还没判过的对数
    pending_by_run: dict[str, int] = field(default_factory=dict)
    pending_by_type: dict[str, int] = field(default_factory=dict)
    # 按主题补进来的对里还没判过的（含与候选池重合的）
    pending_theme: int = 0
    # 只因按主题补判才出现、候选池里没有的待判对
    pending_theme_only: int = 0
    already_judged: int = 0
    entries_outside_dataset: int = 0
    inconsistent_repeats: int = 0

    @property
    def failed_searches(self) -> int:
        return sum(run.failed_searches for run in self.runs)


@dataclass(frozen=True)
class CollectResult:
    path: Path | None
    written: int
    blank: int
    already_judged: int


# ---- 读运行目录 ----


def resolve_runs(root: Path, patterns: list[str]) -> tuple[list[Path], list[str]]:
    """把 --runs 的参数展开成 runs/ 下的目录。通配符由这里展开：PowerShell 不替程序展开 *。"""
    runs_dir = root / "runs"
    problems: list[str] = []
    found: list[Path] = []
    for pattern in patterns:
        if not pattern or "/" in pattern or "\\" in pattern or pattern in (".", ".."):
            problems.append(
                f"--runs {pattern!r}：只写 experiments/runs/ 下的目录名或通配符，"
                '例如 "20261212*"，不要带路径'
            )
            continue
        if _GLOB_CHARS & set(pattern):
            matches = sorted(p for p in runs_dir.glob(pattern) if p.is_dir())
        else:
            matches = [runs_dir / pattern] if (runs_dir / pattern).is_dir() else []
        if not matches:
            problems.append(f"--runs {pattern!r}：experiments/runs/ 下没有匹配的运行目录")
        for path in matches:
            if path not in found:
                found.append(path)
    return found, problems


def load_run(path: Path) -> tuple[LoadedRun | None, list[str]]:
    """读一次运行的 config.json 和 results.jsonl。格式不对时返回 None 和问题列表。"""
    name = path.name
    problems: list[str] = []
    config_path, results_path = path / "config.json", path / "results.jsonl"
    for required in (config_path, results_path):
        if not required.is_file():
            problems.append(f"运行 {name}：缺少 {required.name}（可能运行到一半就出错了）")
    if problems:
        return None, problems
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        experiment = config["experiment"]
        config_name = str(experiment["name"])
        top_k = experiment.get("top_k")
        complete = config.get("complete") is True
    except (ValueError, KeyError, TypeError) as exc:
        return None, [f"运行 {name}：config.json 格式不对（{type(exc).__name__}）"]

    rankings: dict[str, list[list[str | None]]] = {}
    query_texts: dict[str, str] = {}
    failed = 0
    with results_path.open(encoding="utf-8") as f:
        for number, line in enumerate(f, start=1):
            if not line.strip():
                continue
            where = f"运行 {name} 的 results.jsonl 第 {number} 行"
            try:
                record = json.loads(line)
                query_id = str(record["query_id"])
                text = str(record["query"])
                ok = record["ok"] is True
                ranking = [item["file_id"] for item in record["ranking"]] if ok else None
            except (ValueError, KeyError, TypeError) as exc:
                problems.append(f"{where}：格式不对（{type(exc).__name__}）")
                continue
            previous = query_texts.setdefault(query_id, text)
            if previous != text:
                problems.append(f"{where}：查询 {query_id} 在同一次运行里文字不一致")
            if ranking is None:
                failed += 1
                continue
            rankings.setdefault(query_id, []).append(ranking)
    if problems:
        return None, problems
    return (
        LoadedRun(
            directory=name,
            config_name=config_name,
            started_at=config.get("started_at"),
            complete=complete,
            top_k=top_k if isinstance(top_k, int) else None,
            repeats=config.get("repeats") if isinstance(config.get("repeats"), int) else None,
            rankings=rankings,
            query_texts=query_texts,
            failed_searches=failed,
        ),
        [],
    )


def check_run(run: LoadedRun, dataset: Dataset, *, depth: int, allow_incomplete: bool) -> list[str]:
    """这次运行能不能拿来做候选池：完整、够深、和现在的查询集、清单对得上。"""
    name = run.directory
    problems: list[str] = []
    if not run.complete and not allow_incomplete:
        problems.append(
            f"运行 {name}：不完整（有检索失败、通道不可用或运行前检查未通过），"
            f"前 {depth} 名不可信；确实要用时加 --allow-incomplete"
        )
    if run.top_k is None:
        problems.append(f"运行 {name}：config.json 里没有 top_k，不知道每条查询取了多少个文件")
    elif run.top_k < depth:
        problems.append(
            f"运行 {name}：每条查询只取了 {run.top_k} 个文件，少于深度 {depth}，"
            "@K 的指标里会混进没判过的文件"
        )
    missing = sorted(set(dataset.queries) - set(run.query_texts))
    if missing:
        problems.append(
            f"运行 {name}：缺少 {len(missing)} 条查询（如 {missing[0]}），"
            "queries.tsv 加过查询之后要重新运行"
        )
    extra = sorted(set(run.query_texts) - set(dataset.queries))
    if extra:
        problems.append(
            f"运行 {name}：有 {len(extra)} 条查询不在 queries.tsv 里（如 {extra[0]}），"
            "这次运行用的不是现在的查询集"
        )
    changed = sorted(
        q
        for q, text in run.query_texts.items()
        if q in dataset.queries and dataset.queries[q].text != text
    )
    if changed:
        problems.append(
            f"运行 {name}：{len(changed)} 条查询的文字和 queries.tsv 不一致（如 {changed[0]}），"
            "查询改过之后要重新运行"
        )
    unknown = sorted(
        {
            f
            for reps in run.rankings.values()
            for ranking in reps
            for f in ranking
            if f is not None and f not in dataset.files
        }
    )
    if unknown:
        problems.append(
            f"运行 {name}：排名里有 {len(unknown)} 个文件不在 manifest.csv 里（如 {unknown[0]}），"
            "清单改过之后要重新导入、重新运行"
        )
    return problems


def run_pairs(run: LoadedRun, depth: int) -> tuple[set[Pair], int, int]:
    """这次运行每条查询前 depth 名的（查询，文件）对；多次重复取并集。

    返回（对的集合，数据集外的条目数，各次重复前 depth 名不一致的查询数）。
    """
    pairs: set[Pair] = set()
    outside = inconsistent = 0
    for query_id, repetitions in run.rankings.items():
        tops = [ranking[:depth] for ranking in repetitions]
        if any(top != tops[0] for top in tops[1:]):
            inconsistent += 1
        for top in tops:
            for file_id in top:
                if file_id is None:
                    outside += 1
                else:
                    pairs.add((query_id, file_id))
    return pairs, outside, inconsistent


# ---- 按主题补判图片 ----


def theme_of(path: str) -> str | None:
    """原文件所在的第一层目录就是它的主题；直接放在 files/ 下的文件没有主题。"""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    return parts[0] if len(parts) > 1 else None


def query_notes_path(root: Path) -> Path:
    return root / "annotation" / "query_notes.tsv"


def load_query_themes(root: Path, dataset: Dataset) -> tuple[dict[str, list[str]], list[str]]:
    """读查询备注里的 themes 列。视觉型、混合型查询必须写，写的主题必须是清单里出现过的目录。"""
    problems: list[str] = []
    path = query_notes_path(root)
    if not path.is_file():
        return {}, [f"--theme-images 要读 annotation/{path.name}，文件不存在"]
    known_themes = {t for f in dataset.files.values() if (t := theme_of(f.path)) is not None}
    themes: dict[str, list[str]] = {}
    for number, row in _rows(path, QUERY_NOTES_COLUMNS, "\t", problems):
        where = f"{path.name} 第 {number} 行"
        query_id = row["query_id"]
        if query_id not in dataset.queries:
            problems.append(f"{where}：query_id {query_id!r} 不在 queries.tsv 里")
            continue
        if query_id in themes:
            problems.append(f"{where}：query_id {query_id} 重复")
            continue
        names = [t.strip() for t in _THEME_SEPARATORS.split(row["themes"]) if t.strip()]
        for theme in names:
            if theme not in known_themes:
                problems.append(
                    f"{where}：主题 {theme!r} 不是清单里任何文件所在的目录"
                    "（datasets/files/<主题>/…）"
                )
        themes[query_id] = names
    for query_id, query in dataset.queries.items():
        if query.type in THEME_QUERY_TYPES and not themes.get(query_id):
            problems.append(f"{path.name}：{query.type} 查询 {query_id} 没有写 themes")
    return themes, problems


def theme_pairs(dataset: Dataset, themes: dict[str, list[str]]) -> set[Pair]:
    """视觉型、混合型查询 × 它所在主题下的全部图片。"""
    pairs: set[Pair] = set()
    for query_id, query in dataset.queries.items():
        if query.type not in THEME_QUERY_TYPES:
            continue
        wanted = set(themes.get(query_id, []))
        for file in dataset.files.values():
            if file.type == "image" and theme_of(file.path) in wanted:
                pairs.add((query_id, file.file_id))
    return pairs


# ---- pool ----


def _judged(dataset: Dataset, pair: Pair) -> bool:
    # 等级 0 也算判过：qrels 里出现过的对都不再列出
    return pair[1] in dataset.qrels.get(pair[0], {})


def compute_pool(
    root: Path,
    patterns: list[str],
    *,
    depth: int = DEFAULT_DEPTH,
    theme_images: bool = False,
    allow_incomplete: bool = False,
) -> tuple[Dataset, PoolResult]:
    """读数据集和运行目录，算出还没判过的对。任何问题都收集起来一次报告（PoolError）。

    数据集本身不合法时抛 DatasetError（与 validate 相同的报告）。
    """
    if depth < 1:
        raise PoolError(["--depth 至少为 1"])
    dataset = load_dataset(root, check_files=False)
    paths, problems = resolve_runs(root, patterns)
    runs: list[LoadedRun] = []
    for path in paths:
        run, run_problems = load_run(path)
        problems += run_problems
        if run is not None:
            problems += check_run(run, dataset, depth=depth, allow_incomplete=allow_incomplete)
            runs.append(run)
    themes: dict[str, list[str]] = {}
    if theme_images:
        themes, theme_problems = load_query_themes(root, dataset)
        problems += theme_problems
    if problems:
        raise PoolError(problems)

    result = PoolResult(
        runs=runs, depth=depth, theme_images=theme_images, allow_incomplete=allow_incomplete
    )
    candidates: set[Pair] = set()
    for run in runs:
        pairs, outside, inconsistent = run_pairs(run, depth)
        result.entries_outside_dataset += outside
        result.inconsistent_repeats += inconsistent
        result.pending_by_run[run.directory] = sum(1 for p in pairs if not _judged(dataset, p))
        candidates |= pairs
    from_themes = theme_pairs(dataset, themes) if theme_images else set()
    every = candidates | from_themes
    result.pending = sorted(p for p in every if not _judged(dataset, p))
    result.already_judged = len(every) - len(result.pending)
    result.pending_theme = sum(1 for p in from_themes if not _judged(dataset, p))
    result.pending_theme_only = sum(1 for p in from_themes - candidates if not _judged(dataset, p))
    counts = Counter(dataset.queries[q].type for q, _ in result.pending)
    result.pending_by_type = {t: counts[t] for t in QUERY_TYPES}
    return dataset, result


def check_name(name: str) -> None:
    if not NAME_PATTERN.fullmatch(name):
        raise PoolError([f"--name {name!r}：只能用字母、数字、_、-，不带扩展名，例如 pool-01"])


def pool_paths(root: Path, name: str) -> tuple[Path, Path]:
    directory = root / "annotation"
    return directory / f"{name}.csv", directory / f"{name}.meta.json"


def render_pool_csv(dataset: Dataset, pending: list[Pair]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(POOL_COLUMNS)
    for query_id, file_id in pending:
        query = dataset.queries[query_id]
        writer.writerow(
            [query_id, query.type, query.text, file_id, dataset.files[file_id].path, "", ""]
        )
    return buffer.getvalue()


def pool_meta(name: str, result: PoolResult) -> dict[str, Any]:
    """候选池是怎么来的。不记每一对的来历，保持盲判。"""
    return {
        "name": name,
        "generated_at": datetime.now(UTC).isoformat(),
        "depth": result.depth,
        "theme_images": result.theme_images,
        "allow_incomplete": result.allow_incomplete,
        "runs": [run.summary() for run in result.runs],
        "pending_pairs": len(result.pending),
        "pending_by_type": result.pending_by_type,
        "pending_from_theme_images_only": result.pending_theme_only,
        "already_judged_pairs": result.already_judged,
        "entries_outside_dataset": result.entries_outside_dataset,
        "queries_with_inconsistent_repeats": result.inconsistent_repeats,
        "failed_searches_skipped": result.failed_searches,
    }


def write_pool(root: Path, name: str, dataset: Dataset, result: PoolResult) -> tuple[Path, Path]:
    """写待判列表（UTF-8 带 BOM 的 CSV，WPS、Excel 双击打开中文不乱码）和说明。不覆盖已有文件。"""
    check_name(name)
    csv_path, meta_path = pool_paths(root, name)
    existing = [p for p in (csv_path, meta_path) if p.exists()]
    if existing:
        raise PoolError([f"annotation/{p.name} 已存在，换一个 --name" for p in existing])
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    meta = json.dumps(pool_meta(name, result), ensure_ascii=False, indent=2) + "\n"
    # "x"：文件已存在就失败，不会悄悄覆盖
    with csv_path.open("x", encoding="utf-8-sig", newline="") as f:
        f.write(render_pool_csv(dataset, result.pending))
    with meta_path.open("x", encoding="utf-8") as f:
        f.write(meta)
    return csv_path, meta_path


# ---- collect ----


def read_filled(path: Path, dataset: Dataset) -> tuple[dict[Pair, int], int, int, list[str]]:
    """读填好的待判列表。返回（新判的对 → 等级，空着的行数，与已有标注相同而跳过的行数，问题）。"""
    problems: list[str] = []
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return (
            {},
            0,
            0,
            [
                f"annotation/{path.name} 不是 UTF-8 编码，多半是表格软件另存时改成了 GBK；"
                "另存时请选“CSV UTF-8（逗号分隔）”"
            ],
        )
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = [h.strip() for h in (reader.fieldnames or [])]
    reader.fieldnames = header
    missing = [c for c in COLLECT_COLUMNS if c not in header]
    if missing:
        return {}, 0, 0, [f"annotation/{path.name}：表头缺少 {'、'.join(missing)} 列"]

    grades: dict[Pair, int] = {}
    blank = same = 0
    for row in reader:
        where = f"annotation/{path.name} 第 {reader.line_num} 行"
        values = {c: (row.get(c) or "").strip() for c in COLLECT_COLUMNS}
        if not any((cell or "").strip() for cell in row.values() if isinstance(cell, str)):
            continue
        if not values["grade"]:
            blank += 1
            continue
        if not _GRADE_PATTERN.fullmatch(values["grade"]) or int(float(values["grade"])) > MAX_GRADE:
            problems.append(
                f"{where}：grade 必须是 0 到 {MAX_GRADE} 的整数，实际为 {values['grade']!r}"
            )
            continue
        grade = int(float(values["grade"]))
        query_id, file_id = values["query_id"], values["file_id"]
        if query_id not in dataset.queries:
            problems.append(f"{where}：query_id {query_id!r} 不在 queries.tsv 里")
            continue
        if file_id not in dataset.files:
            problems.append(f"{where}：file_id {file_id!r} 不在 manifest.csv 里")
            continue
        pair = (query_id, file_id)
        if pair in grades and grades[pair] != grade:
            problems.append(
                f"{where}：（{query_id}，{file_id}）在这份列表里前面标为 {grades[pair]}，"
                f"这里又标为 {grade}，两处矛盾"
            )
            continue
        previous = dataset.qrels.get(query_id, {}).get(file_id)
        if previous is not None:
            if previous != grade:
                problems.append(
                    f"{where}：（{query_id}，{file_id}）在 qrels/ 里已标为 {previous}，"
                    f"这里标为 {grade}，两处矛盾"
                )
            else:
                same += 1
            continue
        grades[pair] = grade
    return grades, blank, same, problems


def collect(root: Path, name: str) -> CollectResult:
    """把 annotation/<name>.csv 转成 qrels/<name>.tsv。有任何问题就一行也不写（PoolError）。"""
    check_name(name)
    csv_path, _ = pool_paths(root, name)
    qrels_path = root / "qrels" / f"{name}.tsv"
    if qrels_path.exists():
        raise PoolError([f"qrels/{qrels_path.name} 已存在，不覆盖"])
    if not csv_path.is_file():
        raise PoolError([f"annotation/{csv_path.name} 不存在，先运行 pool --name {name}"])
    dataset = load_dataset(root, check_files=False)
    grades, blank, same, problems = read_filled(csv_path, dataset)
    if problems:
        raise PoolError(problems)
    if not grades:
        return CollectResult(path=None, written=0, blank=blank, already_judged=same)

    lines = ["\t".join(QREL_COLUMNS)]
    lines += [f"{q}\t{f}\t{g}" for (q, f), g in sorted(grades.items())]
    # 先写成 load_dataset 不会读的名字（它只读 *.tsv），写完再改名
    temporary = qrels_path.with_name(f".{qrels_path.name}.tmp")
    # 固定用 LF：qrels 进 Git，冻结时要记 sha256，不能随 Windows 的换行符变
    with temporary.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    try:
        temporary.rename(qrels_path)
    finally:
        temporary.unlink(missing_ok=True)
    try:
        load_dataset(root, check_files=False)
    except DatasetError as exc:
        # 写进去之后整个数据集不合法（正常不会发生）：删掉刚写的文件，qrels/ 恢复原样
        qrels_path.unlink(missing_ok=True)
        raise PoolError(
            [f"写入后数据集检查没通过，已删除 qrels/{qrels_path.name}", *exc.problems]
        ) from exc
    return CollectResult(path=qrels_path, written=len(grades), blank=blank, already_judged=same)
