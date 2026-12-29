"""本机动作的最短调用提示。帮助和参数校验共用动作名，不依赖工程或用户目录。"""

import argparse

# 动作名对应用途、常用参数及输入提示。优先给出预览调用，避免混淆草稿和原板。
GUIDES: dict[str, tuple[str, str, str]] = {
    "drive-review": (
        "按需测量功率器件、采样保护参数或实际铜路径，不启动编辑器",
        """--source 工程.epro2 --json '{"paths":{"source":"R1.1","target":"R2.1"}}' --brief""",
        "任选 compatibility、parameters、paths。也可给 --input-file 和 --output-file。见 references/board_audit.md。",
    ),
    "material-audit": (
        "只读核对真实物料、图板器件、采购数量与本地封装变体",
        "--source 工程.epro2 --output-file 新报告.json --brief",
        "可选 --input-file 配置 bom、variants、expected 与 expected_scope。见 references/design_workflow.md。",
    ),
    "board-audit": (
        "归档与制造层只读复核",
        "--source 工程.epro2 --input-file 核查.json --output-file 新报告.json --brief",
        "可选 gerber、previous、evidence、materials、required_evidence、drive。无制造包时跳过制造层。详见 references/board_audit.md。",
    ),
    "routers": (
        "本机布线器管理",
        "--router 标识 --router-config 受信配置.json",
        "无参数列出。替换加 --replace。保留标识并用 --default 设默认或 --remove 移除登记。--export-grid 空目录 导出可改源码。",
    ),
    "trial-route": (
        "本地多引擎双层试布与四层分网试布",
        "--input-file 试布.json --router grid --output-file 新回执.json",
        "省略 --router 用默认引擎，或单次用 --router-config 引擎.json。archive 为归档或分文件工程，cases 最多三案。默认试铺 GND，四层用 grid 并传 L3 电源网 power_nets。详见 references/trial_route.md。",
    ),
    "show": (
        "精确查已存回执中的位号、网络和字段",
        "--input-file 新回执.json --ref U1 --net GND --field todo",
        "普通字段可直接读 JSON。--field 按路径取值，数组从 0 开始。"
        "对 continue 或 handoff 完整回执可重复传 --ref、--net，精确保留同名件与同脚多盘。"
        "查询成功不代表原动作成功。",
    ),
    "workbench": (
        "打开本机工作台",
        "--source 工程.eprj3",
        "在后台运行，端口自动分配。网页操作只改共享草稿。详见 references/workbench.md。",
    ),
    "continue": (
        "接续工作台草稿",
        "--scope 草稿标识 --actor 会话名 --brief --output-file 新回执.json",
        "也可用 --source 指定工程。先核对基线、busy、手调与批注。用 show 按位号或网名取详情。接续不授权写板。",
    ),
    "collaborate": (
        "协作读写草稿",
        "--input-file 请求.json --brief --output-file 新回执.json",
        '查看详情用 {"scope":"草稿标识","details":true}。修改需核对版本，见 references/workbench.md。',
    ),
    "doctor": (
        "诊断本机运行环境",
        "",
        "仅查连接或模式优先用 lceda-pro doctor 或 lceda-pro mode query。这里还核对本地工程目录。",
    ),
    "init": (
        "初始化或选择历史模块库",
        "--list-libraries",
        "查料无需初始化。列库不建库，自动初始化可能新建库。明确换库用 --switch-library --source 库.eprj3。",
    ),
    "create": (
        "新建本地工程",
        "--input-file 新建.json",
        "需明确委托新建，直接创建工程。提供 name，板框用 width_mm、height_mm，图页用 pages。",
    ),
    "layers": (
        "核对实际出图与分面丝印",
        "--source 工程.eprj3",
        "只读层叠或导出 Gerber 可用原生 API。此处对照全图、文字和开窗。",
    ),
    "mechanical": (
        "检查三维装配",
        "--input-file 检查.json",
        '用 {"record":"实读回执号"} 引用 inspect、review 或成功重开的 apply。缺模型须单列。',
    ),
    "inspect": (
        "实读并索引工程",
        "--source 工程.eprj3 --brief --output-file 实读.json",
        "首次实读会记忆工程。仅查单脚可用原生 CLI。只读其他工程用 review，明确换目标才加 --switch-project。",
    ),
    "review": (
        "只读检查工程",
        "--source 工程.eprj3 --brief --output-file 检查.json",
        "也可指定 .epro2 离线检查。不切换修改目标。摘要未列出的检查须展开原回执。",
    ),
    "explore": (
        "试算布局候选",
        "--input-file 试算.json --brief --output-file 候选.json",
        "用 scan 或 base 引用实读或草稿，指定 targets、变换或 search。试算不写铜。",
    ),
    "compare": (
        "比较两稿",
        "--input-file 比较.json",
        '用 {"left":"草稿号甲","right":"草稿号乙"} 核对两稿的同条件差异。',
    ),
    "undo": ("回到上稿", "--input-file 撤销.json", '用 {"base":"草稿号"} 查上稿，不恢复原板。'),
    "index": (
        "检索历史模块",
        "--input-file 查询.json --brief --output-file 候选.json",
        '例如 {"query":"电机驱动","preview_limit":1}。无查询词时浏览绑定库。指定旧工程加 --source。'
        "只检索不入库。需要派生时，reuse 用 index_run 和 candidate_number 引用候选。",
    ),
    "legacy": (
        "预览或导入旧母版",
        "--source 旧资产根目录",
        "默认只预览。仅明确要求导入指定版本时写个人母版目录，见 references/cbb_and_eco.md。",
    ),
    "note": (
        "记录模块说明",
        "--input-file 说明.json",
        "按 revision 区分 description、conditions、inference 和 observations，勿把推断记成实测。",
    ),
    "append": (
        "追加到原生库",
        "--input-file 入库.json",
        "传 module、revision 预览。仅明确授权入库时按 references/cbb_and_eco.md 确认并重开核验。",
    ),
    "reuse": (
        "派生图板蓝图",
        "--input-file 派生.json --brief --output-file 蓝图.json",
        "按 index_run 与 candidate_number 选候选，或用 --source 指定历史板。图页或归档用 channels，母版用 instances。"
        "核对脚网、锚点和供电域。按来源位号查原生库补 material_bindings，用 part_name 保留原生品名、note 记录依据。修改时传 reuse_run 和变更位号整行。仅明确要求收藏时加 save_card。见 references/cbb_and_eco.md。",
    ),
    "synthesize": (
        "预检或落图接网",
        "--source 工程.eprj3 --input-file 设计.json --dry-run",
        "传 blueprint 或 reuse_run、reuse_runs。可直接追加 components 或 host_pin_links，用 scan 或目标工程预演。选料用原生库。重开按 ports 核对实际接点。",
    ),
    "schematic": (
        "检查或整理原理图",
        "--source 工程.eprj3 --page 图页名 --inspect-only",
        "少量图元可直接用原生 API。批量整理时保护图框和批注，重开核对脚网。可用 archive 或 scan 指定基线。",
    ),
    "place": (
        "预检或落板布局",
        "--source 工程.eprj3 --input-file 布局.json --dry-run",
        "单件可用原生 API。批量传 poses（mil）、reuse_run 或 reuse_runs。落图后用 reopened_run 和 auto_fit=true 试排，place_run 续用预演，poses 可单独覆盖。默认只整理目标位号。核对位姿、非目标和制版。",
    ),
    "eco": (
        "预检或执行改版",
        "--input-file 改版.json --dry-run",
        "用 archive 或 scan 指定基线。改值不等于换料，replace_device 仅限明确授权的换料。重开后核对端点、保留件和实际料号。",
    ),
    "manual": (
        "摘录并核实手册图页",
        "--input-file 手册.json",
        '按型号后缀、封装和手册版本核对原页。需要存证时给 url 和 pages，或用 {"scan":"实读号","part":"U1","pages":[1]}。',
    ),
    "draft": (
        "生成布局草案",
        "--input-file 草案.json",
        "用 scan 或 base 引用实读或上稿，保留固定项和预留区。详见 references/layout_workflow.md。",
    ),
    "cancel": (
        "取消草案",
        "--input-file 取消.json",
        '用 {"draft":"未执行的草案号"} 取消，不改原板。',
    ),
    "apply": (
        "提交草案到原板",
        "--input-file 提交.json",
        "直接写板，仅接受 draft 字段。须有对应布局授权，核对目标、磁盘基线与草案范围。",
    ),
    "restore": (
        "恢复工程备份",
        "--input-file 恢复.json",
        "用 receipt 指定原写入号。写入状态未明时先 reconcile 只读对账。仅明确授权才恢复，禁止覆盖后续编辑。",
    ),
    "remember": (
        "提取个人母版",
        "--input-file 提取.json",
        "用 archive 和 members 指定 .epro2 与位号集合，先预览再按授权保存。原生入库另用 append。",
    ),
    "reconcile": (
        "核对写入状态",
        "--input-file 对账.json",
        '用 {"receipt":"原写入号"} 只读对账。结果未明时停写，不重发、不自动恢复。',
    ),
}


class ActionHelp(argparse.Action):
    """沿用 argparse 的帮助短路，忽略执行参数及文件内容。"""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        action = getattr(namespace, "action", None)
        if action is None:
            parser.print_help()
        else:
            title, options, hint = GUIDES[action]
            print(f"{action} · {title}")
            print(f"用法  -m eda_agent.cli.local {action} {options}".rstrip())
            print(hint)
        parser.exit()
