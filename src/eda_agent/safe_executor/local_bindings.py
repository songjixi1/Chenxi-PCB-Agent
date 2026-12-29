"""历史库绑定、手动切换、首次建库、长期偏好与工程记忆。

选定的历史模块库与当前正在修改的工程严格分离：
- 历史库支持默认同名库自动发现/首次空白建库，也支持用户随时手动选择或切换自定义名称本地工程；
- 索引、说明与母版按库身份隔离，切换库不迁移、不合并、不清空原库内容，也不改变当前修改工程；
- 长期设置只保留历史库选择与设计偏好，不保存单次任务参数或授权。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from eda_agent.eda_adapter import online_project as projects

from .historical_source import folder_snapshot
from .local_skill import NAME, Row, get, put

PREFERENCES_FILE = "preferences.json"
_EPHEMERAL_KEYS = frozenset(
    {
        "task",
        "task_type",
        "target_project",
        "project",
        "source",
        "pcb_size",
        "board_size",
        "operating_conditions",
        "delivery_mode",
        "authorization",
    }
)


def installed_home(default: Path) -> Path:
    """安装器固定个人目录。环境变量改变不能切换库、互斥锁和审计目录。"""
    pin = Path(sys.prefix) / "eda-local-install.json"
    if not pin.exists():
        return default
    saved = get(pin)
    if not isinstance(saved.get("home"), str):
        raise ValueError("安装登记缺少个人目录")
    home = Path(saved["home"])
    if not home.is_absolute() or not home.is_dir() or home.resolve() != home:
        raise ValueError("安装时登记的个人目录已变化")
    return home


def _pin_fields(library: Row | None) -> Row | None:
    if not isinstance(library, dict):
        return None
    fields: Row = {k: library[k] for k in ("index", "root", "account", "boards") if k in library}
    if "name" in library:
        fields["name"] = library["name"]
    if "library_id" in library:
        fields["library_id"] = library["library_id"]
    return fields


def install_pin(home: Path, library: Row | None) -> Path:
    """安装器只在隔离运行环境中登记个人目录与当时的库，不写项目或库内容。"""
    home.mkdir(parents=True, exist_ok=True)
    if home.resolve() != home or not home.is_dir():
        raise ValueError("个人目录身份异常")
    pin = Path(sys.prefix) / "eda-local-install.json"
    put(pin, dict(home=str(home), library=_pin_fields(library)))
    return pin


def _pin_library() -> Row | None:
    pin = Path(sys.prefix) / "eda-local-install.json"
    if not pin.exists():
        return None
    value = get(pin).get("library")
    return value if isinstance(value, dict) else None


def load_preferences(home: Path) -> Row:
    """读取用户长期偏好与首次初始化状态。未初始化时返回默认结构。"""
    path = home / PREFERENCES_FILE
    if not path.is_file():
        return dict(
            initialized=False,
            library_mode="unset",
            design_preferences="",
            updated_at=None,
        )
    data = get(path)
    if not isinstance(data, dict):
        raise ValueError("个人长期偏好文件损坏")
    return dict(
        initialized=bool(data.get("initialized", False)),
        library_mode=str(data.get("library_mode") or "unset"),
        design_preferences=data.get("design_preferences", ""),
        updated_at=data.get("updated_at"),
    )


def save_preferences(
    home: Path,
    preferences: str | Row | None = None,
    *,
    library_mode: str | None = None,
    initialized: bool = True,
) -> Row:
    """只保存长期设置（历史库模式与个人设计偏好），拒绝把单次任务参数混入长期偏好。"""
    home.mkdir(parents=True, exist_ok=True)
    current = load_preferences(home)
    if isinstance(preferences, dict):
        bad = sorted(k for k in preferences if str(k).lower() in _EPHEMERAL_KEYS)
        if bad:
            raise ValueError(f"初始化与长期设置不收集单次工程参数：{', '.join(bad)}")
        design_pref: str | Row = dict(preferences)
    elif isinstance(preferences, str):
        design_pref = preferences.strip()
    elif preferences is None:
        design_pref = current["design_preferences"]
    else:
        raise ValueError("设计偏好应为文字或键值对象")

    mode = library_mode if library_mode is not None else current["library_mode"]
    if mode not in ("unset", "auto", "manual", "none"):
        raise ValueError("无效的历史模块库模式")
    saved: Row = dict(
        initialized=bool(initialized),
        library_mode=mode,
        design_preferences=design_pref,
        updated_at=time.time(),
    )
    put(home / PREFERENCES_FILE, saved)
    return saved


def onboarding_summary(home: Path) -> Row:
    """汇总当前初始化状态，用于判断新用户开场与长期设置回显。"""
    prefs = load_preferences(home)
    lib_status = "UNBOUND"
    lib_name = None
    lib_index = None
    lib_id = None
    marker = home / "library.json"
    if marker.is_file():
        try:
            saved = bound_library(home)
            lib_status = "BOUND"
            lib_name = saved.get("name") or NAME
            lib_index = saved.get("index")
            lib_id = saved.get("library_id")
        except ValueError as exc:
            lib_status = "UNAVAILABLE"
            lib_index = get(marker).get("index")
            lib_name = get(marker).get("name") or NAME
            prefs = dict(prefs, library_error=str(exc))
    return dict(
        initialized=bool(prefs["initialized"]),
        greeting_required=not bool(prefs["initialized"]),
        library_mode=prefs["library_mode"],
        design_preferences=prefs["design_preferences"],
        library_status=lib_status,
        library_name=lib_name,
        library_index=lib_index,
        library_id=lib_id,
    )


def library_id_for(path: Path, account: str) -> str:
    """为每个本地历史库生成稳定的隔离目录标识。"""
    normalized = str(path.resolve()) if path.exists() else str(path)
    return sha256(f"{account}\0{normalized.casefold()}".encode()).hexdigest()[:16]


def library_storage(home: Path, marker: Row) -> Path:
    """返回指定库身份对应的隔离数据目录。"""
    lid = str(marker.get("library_id") or "")
    if not lid:
        lid = library_id_for(Path(str(marker["index"])), str(marker.get("account") or ""))
    folder = home / "libraries" / lid
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def library_index_file(home: Path, marker: Row) -> Path:
    return library_storage(home, marker) / "index.json"


def library_notes_file(home: Path, marker: Row) -> Path:
    return library_storage(home, marker) / "notes.json"


def library_assets_root(home: Path, marker: Row | None = None) -> Path:
    """历史库已绑定时按库隔离母版目录；未绑定时回退到个人默认母版目录。"""
    if marker is None:
        return home / "assets"
    return library_storage(home, marker) / "assets"


def _current_project_path(home: Path) -> Path | None:
    file = home / "current-project.json"
    if not file.is_file():
        return None
    try:
        row = get(file)
        src = row.get("source")
        if isinstance(src, str) and src.strip():
            return Path(src).resolve()
    except (OSError, ValueError):
        return None
    return None


def _project_roots() -> list[Path]:
    """只读取已存在的本机客户端配置，不启动客户端、不改工程列表。"""
    roots: list[Path] = []
    for name in ("LCEDA-Pro", "EasyEDA-Pro"):
        config = Path.home() / "Documents" / name / "config.json"
        if not config.is_file():
            continue
        try:
            data = json.loads(config.read_text("utf-8-sig"))
        except (OSError, ValueError):
            continue
        values = data.get("APP_PROJECT_DIR")
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            path = Path(value)
            if path.is_absolute() and path.is_dir() and path.resolve() == path:
                roots.append(path)
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _library_record(
    path: Path,
    roots: list[Path],
    *,
    allow_custom_name: bool = False,
    home: Path | None = None,
) -> Row:
    if (
        path.suffix.lower() != ".eprj3"
        or path.parent.name != path.stem
        or not path.is_file()
        or path.resolve(strict=True) != path
    ):
        raise ValueError("历史模块库须为同名目录中存在的本地 .eprj3 工程")
    if home is not None:
        resolved_home = home.resolve()
        if path.is_relative_to(resolved_home):
            raise ValueError("不能将工具数据目录或备份目录中的工程作为历史模块库")
        current_proj = _current_project_path(resolved_home)
        if current_proj is not None and path == current_proj:
            raise ValueError("不能将当前正在修改的工作工程作为历史模块库")
    if not allow_custom_name:
        if path.parent.name != NAME or path.name != NAME + ".eprj3":
            raise ValueError("自动发现仅匹配默认同名历史模块复用库")
        if not any(path.is_relative_to(root) for root in roots):
            raise ValueError("复用库路径不是已登记目录中的唯一日用库")
    try:
        doc = get(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"历史模块库工程文件无法读取或已损坏：{exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("历史模块库工程文件格式无效")
    boards = doc.get("profile", {}).get("boards", {})
    account = doc.get("owner_uuid")
    doc_name = doc.get("name")
    expected_name = path.stem if allow_custom_name else NAME
    if (
        doc.get("format") != "folder"
        or not isinstance(doc_name, str)
        or not doc_name.strip()
        or doc_name != expected_name
        or not isinstance(account, str)
        or not account.strip()
        or not isinstance(boards, dict)
        or not boards
    ):
        raise ValueError("已有复用库缺少板卡、账号或名称身份")
    return dict(
        library_id=library_id_for(path, account),
        name=doc_name,
        index=str(path),
        root=str(path.parent.parent),
        account=account,
        boards=sorted(boards),
        custom_name=doc_name != NAME,
    )


def list_available_libraries(
    home: Path,
    roots: list[Path] | None = None,
) -> list[Row]:
    """列出已登记本机工程目录中可供手动选择的有效本地 .eprj3 工程。"""
    scan_roots = roots if roots is not None else _project_roots()
    current_proj = _current_project_path(home)
    bound_index: Path | None = None
    marker = home / "library.json"
    if marker.is_file():
        try:
            bound_index = Path(str(get(marker).get("index") or "")).resolve()
        except (OSError, ValueError):
            bound_index = None
    candidates: list[Row] = []
    seen: set[Path] = set()
    for root in scan_roots:
        if not root.is_dir():
            continue
        for folder in sorted(root.iterdir()):
            if not folder.is_dir():
                continue
            eprj = folder / f"{folder.name}.eprj3"
            if not eprj.is_file():
                continue
            try:
                resolved = eprj.resolve(strict=True)
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            is_current = current_proj is not None and resolved == current_proj
            try:
                rec = _library_record(
                    resolved,
                    scan_roots,
                    allow_custom_name=True,
                    home=None if is_current else home,
                )
            except ValueError:
                continue
            candidates.append(
                dict(
                    name=rec["name"],
                    index=rec["index"],
                    root=rec["root"],
                    account=rec["account"],
                    board_count=len(rec["boards"]),
                    library_id=rec["library_id"],
                    is_default_name=rec["name"] == NAME,
                    is_bound=bound_index is not None and resolved == bound_index,
                    is_current_project=is_current,
                    selectable=not is_current,
                    note="当前正在修改的工作工程，不可兼作历史库" if is_current else None,
                )
            )
    candidates.sort(
        key=lambda item: (
            not item["is_bound"],
            not item["is_default_name"],
            str(item["name"]).casefold(),
            str(item["index"]).casefold(),
        )
    )
    return candidates


def _same_library(left: Row, right: Row) -> bool:
    keys = ("index", "root", "account", "boards")
    if any(left.get(k) != right.get(k) for k in keys):
        return False
    left_name = left.get("name") or NAME
    right_name = right.get("name") or NAME
    return left_name == right_name


def _save_library(home: Path, saved: Row, *, allow_switch: bool = False) -> None:
    marker = home / "library.json"
    if marker.exists() and not allow_switch:
        if not _same_library(get(marker), saved):
            raise ValueError("复用库已绑定；如需更换请明确使用手动选择或切换操作")
        return
    put(marker, saved, new=not marker.exists())
    library_storage(home, saved)
    pin = Path(sys.prefix) / "eda-local-install.json"
    if pin.exists():
        item = get(pin)
        if item.get("home") == str(home) and (allow_switch or item.get("library") is None):
            put(pin, dict(item, library=_pin_fields(saved)))


def bound_library(home: Path, env: Row | None = None) -> Row:
    marker = home / "library.json"
    if not marker.is_file():
        raise ValueError("尚未绑定历史模块复用库")
    saved: Row = get(marker)
    pin_library = _pin_library()
    if pin_library is not None and not _same_library(pin_library, saved):
        raise ValueError("与安装登记的复用库绑定不符，请重新核实或明确切换")
    path = Path(saved["index"])
    lib_name = str(saved.get("name") or NAME)
    if (
        saved.get("trial")
        or not saved.get("boards")
        or not path.is_absolute()
        or path != Path(saved["root"]) / lib_name / (lib_name + ".eprj3")
        or not path.is_file()
        or path.resolve(strict=True) != path
        or (
            env
            and (
                (saved["account"] != env["account_uuid"] and not env.get("offline_principal"))
                or (not saved.get("custom_name") and saved["root"] not in env["roots"])
            )
        )
    ):
        raise ValueError("原库路径、账号或登记目录变化，不自动改绑或新建")
    try:
        doc = get(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"原库工程文件损坏或不可读：{exc}") from exc
    if (
        doc.get("name") != lib_name
        or doc.get("owner_uuid") != saved["account"]
        or not set(saved["boards"]) <= set(doc.get("profile", {}).get("boards", {}))
    ):
        raise ValueError("原库身份变化，不自动改绑或新建")
    enriched = dict(saved)
    enriched.setdefault("name", lib_name)
    enriched.setdefault("custom_name", lib_name != NAME)
    enriched.setdefault("library_id", library_id_for(path, str(saved["account"])))
    return enriched


def find_library(
    home: Path,
    source: str | None = None,
    *,
    allow_custom_name: bool = False,
    roots_override: list[Path] | None = None,
) -> Row:
    """只读发现既有库。自动发现只匹配默认同名库；显式指定时可接受自定义名称本地工程。"""
    if source:
        candidate = Path(source)
        if not candidate.exists():
            raise FileNotFoundError(f"指定的历史模块库不存在：{source}")
        explicit = candidate.resolve(strict=True)
        roots = list(roots_override) if roots_override is not None else _project_roots()
        if not allow_custom_name and explicit != Path(explicit.parent.parent) / NAME / (
            NAME + ".eprj3"
        ):
            raise ValueError("指定路径不是默认历史模块复用库索引；如需使用自定义库名请明确手动选择")
        if not any(explicit.is_relative_to(root) for root in roots):
            roots = [*roots, explicit.parent.parent]
        return _library_record(explicit, roots, allow_custom_name=allow_custom_name, home=home)
    roots = list(roots_override) if roots_override is not None else _project_roots()
    if not roots:
        raise ValueError("未发现已登记的本机工程目录")
    hits: list[Path] = []
    for root in roots:
        path = root / NAME / (NAME + ".eprj3")
        if path.is_file():
            hits.append(path)
    if not hits:
        raise FileNotFoundError("未找到已有的历史模块复用库")
    if len(hits) > 1:
        listed = "；".join(str(p) for p in hits)
        raise ValueError(f"存在多个同名历史模块复用库，请用 --source 指定准确路径：{listed}")
    return _library_record(hits[0], roots, allow_custom_name=False, home=home)


def select_library(
    home: Path,
    source: str,
    *,
    env: Row | None = None,
    verify_readable: bool = True,
) -> Row:
    """用户明确手动选择或切换历史模块库（支持自定义工程名称）。

    先完成账号、路径、工程身份与可读性验证；失败或取消时保持原绑定完全不变。
    切换不迁移、不合并、不清空任一源工程，也不改变当前正在编辑的目标工程。
    """
    home.mkdir(parents=True, exist_ok=True)
    candidate = Path(source)
    if not candidate.exists():
        raise FileNotFoundError(f"指定的历史模块库不存在，未修改原绑定：{source}")
    explicit = candidate.resolve(strict=True)
    roots = list(Path(r) for r in env["roots"]) if env and env.get("roots") else _project_roots()
    saved = _library_record(explicit, roots, allow_custom_name=True, home=home)
    if env and saved["account"] != env["account_uuid"] and not env.get("offline_principal"):
        raise ValueError("所选历史模块库账号与当前客户端不符，未修改原绑定")
    if verify_readable:
        has_docs = any(explicit.parent.rglob("*.esch2")) or any(explicit.parent.rglob("*.epcb2"))
        if has_docs:
            try:
                folder_snapshot(explicit)
            except Exception as exc:
                raise ValueError(f"所选历史模块库图板文件不可读，未修改原绑定：{exc}") from exc
    marker = home / "library.json"
    previous = get(marker) if marker.is_file() else None
    switched = bool(previous is not None and previous.get("index") != saved["index"])
    _save_library(home, saved, allow_switch=True)
    return dict(
        status="SWITCHED" if switched else "BOUND",
        bound=True,
        created=False,
        switched=switched,
        previous_library=previous.get("index") if previous else None,
        **saved,
    )


def initialize_library(
    home: Path,
    source: str | None = None,
    *,
    switch: bool = False,
    auto_create: bool = False,
    env: Row | None = None,
    create_callback: Callable[[], Path] | None = None,
    roots_override: list[Path] | None = None,
) -> Row:
    """初始化、首次自动建库或手动选择/切换历史模块库。

    - switch=True：显式手动切换，须给出有效 source，允许自定义名称；失败保持原绑定。
    - 已有 library.json 且未要求 switch：有效则沿用；失效返回 UNAVAILABLE，不当作新用户自动重建。
    - 首次无绑定且给出 source：允许直接绑定用户指定的有效本地工程（支持自定义名称）。
    - 首次无绑定且自动模式：先复查同名库；唯一有效则直接绑定；重名列准确路径请用户选；
      确认无同名库且 auto_create=True 时在互斥锁内复查后自动创建可编辑空库。
    """
    home.mkdir(parents=True, exist_ok=True)
    if switch:
        if not source:
            raise ValueError("切换历史模块库须明确指定目标本地工程路径")
        return select_library(home, source, env=env)
    marker = home / "library.json"
    if marker.exists():
        try:
            saved = bound_library(home, env)
        except ValueError as exc:
            if source:
                raise
            return dict(status="UNAVAILABLE", bound=False, created=False, reason=str(exc))
        if source and Path(source).resolve(strict=True) != Path(saved["index"]):
            raise ValueError("已绑定历史模块库；如需更换请明确使用手动切换")
        return dict(status="BOUND", bound=True, created=False, **saved)
    if source:
        return select_library(home, source, env=env)
    try:
        saved = find_library(home, None, roots_override=roots_override)
    except FileNotFoundError:
        if not auto_create:
            return dict(
                status="NOT_FOUND",
                bound=False,
                created=False,
                reason="未找到既有历史模块复用库，布局与新设计可独立使用",
            )
        if create_callback is None:
            return dict(
                status="CLIENT_UNAVAILABLE",
                bound=False,
                created=False,
                reason="首次自动创建空白历史模块复用库需要可用的本机嘉立创客户端；可先独立设计",
            )
        with selection_lock(home):
            # 锁内再次核查，防止并发首次启动、重装或中断续跑重复创建同名库。
            if marker.exists():
                existing = bound_library(home, env)
                return dict(status="BOUND", bound=True, created=False, **existing)
            try:
                discovered = find_library(home, None, roots_override=roots_override)
            except FileNotFoundError:
                discovered = None
            if discovered is not None:
                _save_library(home, discovered)
                return dict(status="BOUND", bound=True, created=False, **discovered)
            created_path = create_callback()
            roots = (
                list(roots_override)
                if roots_override is not None
                else (
                    [Path(r) for r in env["roots"]]
                    if env and env.get("roots")
                    else _project_roots()
                )
            )
            if not any(created_path.is_relative_to(root) for root in roots):
                roots = [*roots, created_path.parent.parent]
            created_record = _library_record(
                created_path, roots, allow_custom_name=False, home=home
            )
            _save_library(home, created_record)
            empty_index = dict(
                source=created_record["index"],
                library_id=created_record["library_id"],
                version="",
                modules=[],
            )
            put(library_index_file(home, created_record), empty_index)
            put(home / "index.json", empty_index)
            return dict(status="CREATED_AND_BOUND", bound=True, created=True, **created_record)
    except ValueError as exc:
        if "多个同名" in str(exc):
            raise
        return dict(status="UNAVAILABLE", bound=False, created=False, reason=str(exc))
    _save_library(home, saved)
    return dict(status="BOUND", bound=True, created=False, **saved)


def bind_library(home: Path, env: Row, source: str | None) -> Row:
    """运行期核对已有绑定；无绑定时仅接受显式或唯一自动发现的既有库。"""
    marker = home / "library.json"
    explicit = Path(source).resolve(strict=True) if source else None
    if marker.exists():
        saved = bound_library(home, env)
        if explicit and explicit != Path(saved["index"]):
            raise ValueError("已绑定历史模块库；如需更换请明确使用手动切换")
        return saved
    saved = find_library(home, source, allow_custom_name=bool(source))
    if (saved["account"] != env["account_uuid"] and not env.get("offline_principal")) or (
        not saved.get("custom_name") and saved["root"] not in env["roots"]
    ):
        raise ValueError("已有库账号或登记目录与当前客户端不符")
    _save_library(home, saved)
    return saved


@contextmanager
def selection_lock(home: Path) -> Iterator[None]:
    """串行选择、首次建库与原位提交，进程退出后系统自动释放锁。"""
    db = sqlite3.connect(home / "selection.sqlite", timeout=0)
    try:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise ValueError("当前工程正在核对或提交，不能并发切换") from exc
        yield
    finally:
        db.close()


def selected(home: Path) -> Row:
    file = home / "current-project.json"
    if not file.is_file():
        raise ValueError("首次使用请用 inspect 指定要修改的原工程")
    row: Row = get(file)
    if not row.get("selection"):
        raise ValueError("缺少原工程登记身份")
    return row


def resolve_source(home: Path, action: str, data: Row, plan: Row | None = None) -> Path:
    switched = data.get("switch_project", False)
    if switched and (switched is not True or action != "inspect" or not data.get("source")):
        raise ValueError("切换工程需明确指定 inspect 和新路径")
    path = Path(data.get("source") or selected(home)["source"]).resolve(strict=True)
    if action == "review" and path.suffix.lower() == ".epro2":
        return path
    if path.suffix.lower() != ".eprj3" or path.parent.name != path.stem:
        raise ValueError("仅支持同名目录中的本地原工程")
    if path.stem.startswith(NAME) or path.is_relative_to(home):
        raise ValueError("不能选择复用库、备份或工具数据目录内的工程")
    marker = home / "library.json"
    if marker.is_file():
        try:
            bound_index = Path(str(get(marker).get("index") or "")).resolve()
            if path == bound_index:
                raise ValueError("不能选择当前绑定的历史模块库作为工作工程")
        except OSError:
            pass
    if (home / "current-project.json").exists() and not data.get("source"):
        current = Path(selected(home)["source"])
        if path != current:
            raise ValueError("当前原工程登记路径变化，须重新指定")
    if action == "apply" or (
        action in {"place", "synthesize", "schematic", "eco"} and data.get("execute") is True
    ):
        _verify_write_inputs(home, path, data, plan)
    return path


def _verify_write_inputs(home: Path, target: Path, data: Row, plan: Row | None) -> None:
    """逐项核对请求与计划的来源，不能用一个合法扫描掩盖另一个工程的归档。"""
    from .historical_source import _archive_host, _meta, host_pcbs
    from .local_design import record

    current = selected(home) if (home / "current-project.json").exists() else {}
    project = projects.ids(target)[1]
    if current and (Path(current["source"]) != target or current["project"] != project):
        raise ValueError("写入目标与当前工程不符，请先明确切换工程")

    expected = dict(project_uuid=project)
    if current:
        expected.update(
            account_uuid=current["account"],
            board_uuid=current["board"],
            pcb_doc_uuid=current["pcb"],
            selection=current["selection"],
        )
        profile = get(target).get("profile") or {}
        if "pcbs" in profile:
            pcb = profile["pcbs"].get(current["pcb"])
            if not pcb or pcb.get("board") != current["board"]:
                raise ValueError("当前工程清单中的主板或 PCB 身份已变化")

    def check_identity(row: Row) -> None:
        if any(row.get(k) and row[k] != v for k, v in expected.items()) or (
            row.get("source") and Path(row["source"]).resolve() != target
        ):
            raise ValueError("计划或扫描与目标工程身份不符")

    checked: set[Path] = set()

    def check_scan(scan: Path) -> None:
        if scan in checked:
            return
        if not (scan / "result.json").is_file():
            raise ValueError("扫描缺少工程来源，请重新实读")
        info = get(scan / "result.json")
        if not info.get("source") or info.get("project", project) != project:
            raise ValueError("扫描缺少目标工程来源或工程身份不符")
        check_identity(info)
        live = scan / "before/live.json"
        if live.is_file():
            check_identity(get(live))
        geometry = scan / "geometry.json"
        if geometry.is_file() and (digest := get(geometry).get("archive_sha256")):
            if sha256((scan / "before/board.epro2").read_bytes()).hexdigest() != digest:
                raise ValueError("工程扫描归档已被替换")
        checked.add(scan)

    def check_archive(source: Path) -> None:
        if source == target:
            return
        if source.suffix.lower() != ".epro2":
            raise ValueError("计划来源与目标工程路径不符")
        if source.name == "board.epro2" and source.parent.name == "before":
            scan = source.parent.parent
            if scan.parent == home / "runs" and (scan / "geometry.json").is_file():
                check_scan(scan)
                return
        if (source.parent / "live.json").is_file():
            check_identity(get(source.parent / "live.json"))
        (pcb,) = host_pcbs(_archive_host(source).documents)
        (actual,) = host_pcbs(folder_snapshot(target).documents)
        if pcb.uuid != actual.uuid or _meta(pcb)["board"] != _meta(actual)["board"]:
            raise ValueError("归档主板或 PCB 与目标工程不符")

    for key in ("draft", "base_draft"):
        if data.get(key):
            draft = record(home, str(data[key]))
            if (draft / "binding.json").is_file():
                require_current(home, get(draft / "binding.json"))
            check_scan(record(home, get(draft / "design.json")["scan"]))

    inputs = [data]
    if plan is not None:
        inputs.append(plan)
    if data.get("plan_run"):
        inputs.append(get(record(home, str(data["plan_run"])) / "eco-plan.json"))
    if supplied := data.get("plan"):
        inputs.append(supplied if isinstance(supplied, dict) else get(Path(supplied)))
    plan_identity = {"project": project}
    if current:
        plan_identity.update({k: current[k] for k in ("account", "board", "pcb")})
    for row in inputs:
        check_identity(row)
        if row is not data and any(row.get(k) and row[k] != v for k, v in plan_identity.items()):
            raise ValueError("计划与目标工程身份不符")
        if row.get("scan"):
            check_scan(record(home, str(row["scan"])))
        for key in ("source_archive", "archive", "host_archive"):
            if row.get(key):
                check_archive(Path(row[key]).resolve(strict=True))


def project_identity(path: Path, live: Row) -> Row:
    return dict(
        source=str(path),
        account=live["account_uuid"],
        project=live["project_uuid"],
        board=live["board_uuid"],
        pcb=live["pcb_doc_uuid"],
    )


def select_verified(
    home: Path,
    action: str,
    data: Row,
    path: Path,
    live: Row,
    env: Row,
    *,
    save_result: Callable[[str | None], None] | None = None,
) -> str | None:
    """只在完整实读成功后记忆设计目标。单独查看其他工程不改变选择。"""
    marker = home / "current-project.json"
    with selection_lock(home):
        previous = selected(home) if marker.exists() else {}
        binding = _verified_binding(previous, action, data, path, live, env)
        token = str(binding["selection"]) if binding else None
        if save_result:
            save_result(token)
        if binding and binding != previous:
            put(marker, binding, new=not previous)
        return token


def _verified_binding(
    previous: Row, action: str, data: Row, path: Path, live: Row, env: Row
) -> Row | None:
    actual = project_identity(path, live)
    if (
        actual["account"] != env["account_uuid"]
        or str(path.parent.parent) not in env["roots"]
        or actual["project"] != projects.ids(path)[1]
        or not all(actual.values())
    ):
        raise ValueError("工程、主板或账号身份未核实")
    if previous and Path(previous["source"]) == path:
        if any(previous[k] != value for k, value in actual.items()):
            raise ValueError("原路径的工程、账号或板卡身份变化，停止操作")
        if action != "inspect" or data.get("switch_project") is not True:
            return previous
    if action != "inspect":
        return None
    if previous and data.get("switch_project") is not True:
        return None
    if previous and previous["account"] != actual["account"]:
        raise ValueError("不得跨账号接管当前修改工程")
    return dict(**actual, selection=secrets.token_hex(16))


def require_current(home: Path, binding: Row) -> None:
    row = selected(home)
    if any(
        row[k] != binding.get(k)
        for k in ("selection", "source", "project", "account", "board", "pcb")
    ):
        raise ValueError("当前原工程与草案身份不符或工程已切换，须重新实读并预览")
