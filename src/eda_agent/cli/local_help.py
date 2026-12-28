"""本机动作的最短调用提示。帮助和参数校验共用动作名，不依赖工程或用户目录。"""

import argparse

# 动作名对应用途、常用参数及输入提示。优先给出预览调用，避免混淆草稿和原板。
GUIDES: dict[str, tuple[str, str, str]] = {
    "board-audit": (
        "归档与制造层只读复核",
        "--source 工程.epro2 --input-file 核查.json --output-file 新报告.json --brief",
        "可选配置含 gerber、previous、evidence。无制造包只报告归档。详见 references/board_audit.md。",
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
        "展开已存回执",
        "--input-file 新回执.json --ref U1 --net GND --field todo",
        "仅离线读回执，读取成功不代表原动作成功。--field 按路径取值，数组从 0 开始。"
        "对 continue 或 handoff 完整回执，--ref 按位号查器件，--net 按网名查端点。"
        "三种参数可混用、重复，位号和网名按原文精确匹配。",
    ),
    "workbench": (
        "打开本机工作台",
        "--source 工程.eprj3",
        "在后台运行，端口自动分配。网页操作只改共享草稿。详见 references/workbench.md。",
    ),
    "continue": (
        "读取草稿增量",
        "--scope 草稿标识 --actor 会话名 --brief --output-file 新回执.json",
        "也可用 --source 指定工程。先核对基线、busy、手调与批注。用 show 按位号或网名取详情。接续不授权写板。",
    ),
    "collaborate": (
        "协作读写草稿",
        "--input-file 请求.json --brief --output-file 新回执.json",
        '查看详情用 {"scope":"草稿标识","details":true}。修改需核对版本，见 references/workbench.md。',
    ),
    "doctor": ("检查环境", "", "优先用 lceda-pro doctor 和 lceda-pro mode query。"),
    "init": (
        "初始化或选库",
        "--list-libraries",
        "列库不建库。明确换库用 --switch-library --source 库.eprj3。自动初始化可能新建库。",
    ),
    "create": (
        "新建本地工程",
        "--input-file 新建.json",
        "需明确委托新建，直接创建工程。提供 name，板框用 width_mm、height_mm，图页用 pages。",
    ),
    "layers": ("检查制板图层", "--source 工程.eprj3", "核实原生导出图层，分面检查。"),
    "mechanical": (
        "检查三维装配",
        "--input-file 检查.json",
        '用 {"record":"实读回执号"} 引用 inspect、review 或成功重开的 apply。缺模型须单列。',
    ),
    "inspect": (
        "实读并索引工程",
        "--source 工程.eprj3 --brief --output-file 实读.json",
        "首次会记忆工程。只读其他工程用 review，明确换目标才加 --switch-project。",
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
        '查询文件例如 {"query":"电机"}。默认查绑定库，指定历史工程加 --source。'
        "只检索不入库。核对差异后把 run 和 candidate_number 交给 reuse。",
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
        "按 index_run 与 candidate_number 选已核实来源，图页或归档用 channels，母版用 instances。"
        "核对逐脚、锚点和供电域。仅要求收藏时加 save_card。按 card_id 补料可用 material_bindings，"
        "明确保存建议才用 save_material_proposals，核对工况后用 use_material_proposals。见 references/cbb_and_eco.md。",
    ),
    "synthesize": (
        "预检或落图接网",
        "--source 工程.eprj3 --input-file 设计.json --dry-run",
        "传 blueprint 或 reuse_run、reuse_runs，指定 page_name。授权执行后重开核对图板逐脚网络。",
    ),
    "schematic": (
        "检查或整理原理图",
        "--source 工程.eprj3 --page 图页名 --inspect-only",
        "先只读诊断，也可指定 .epro2。整理需保留图框与用户标注，重开核对引脚网络。",
    ),
    "place": (
        "预检或落板布局",
        "--source 工程.eprj3 --input-file 布局.json --dry-run",
        "用 poses 指定位姿或传 reuse_run、reuse_runs。坐标用 mil。明确授权执行后重开核对位姿与网表。",
    ),
    "eco": (
        "预检或执行改版",
        "--input-file 改版.json --dry-run",
        "用 archive 或 scan 指定基线。授权执行前核对目标，重开后查端点、保留件和料号。用 --brief 配合 --output-file 查看差异。",
    ),
    "manual": (
        "查器件手册",
        "--input-file 手册.json",
        '例如 {"scan":"实读号","part":"U1","pages":[1]}，也可传 url 和 pages。核对封装与原页。',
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
        "先 reconcile 对账。用 receipt 指定原写入号，明确获准恢复后才确认，禁止覆盖后续编辑。",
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
