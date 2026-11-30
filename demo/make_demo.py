"""生成演示用资料与带标黄槽位的 Word 模板。

跑法：python -m demo.make_demo
"""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from docx.shared import Pt

DEMO = Path(__file__).resolve().parent
MAT = DEMO / "materials"
TPL = DEMO / "templates"


def _hl(paragraph, text: str) -> None:
    """在段落末尾追加一段标黄文字（模拟人工填模板时留的提示位）。"""
    run = paragraph.add_run(text)
    run.font.highlight_color = WD_COLOR_INDEX.YELLOW


def make_materials() -> Path:
    MAT.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_heading("XY-101 大鼠重复给药毒性试验原始资料汇编", level=1)

    doc.add_heading("一、受试物信息", level=2)
    doc.add_paragraph("受试物名称：XY-101（游离碱）。生产批号：20250312。性状：白色结晶性粉末，纯度 99.2%。")
    doc.add_paragraph("溶媒：0.5% 羧甲基纤维素钠水溶液。受试物现用现配，配制后 4 小时内使用。")

    doc.add_heading("二、试验目的", level=2)
    doc.add_paragraph("本试验旨在评价 XY-101 经灌胃重复给药 28 天对 SD 大鼠的潜在毒性反应及其可逆性，确定无毒反应剂量（NOAEL），为后续临床研究剂量选择提供依据。")

    doc.add_heading("三、试验动物", level=2)
    doc.add_paragraph("种属品系：SD 大鼠，SPF 级，6-7 周龄。雌雄各半，每组 10 只。动物生产许可证号 SCXK(京)2023-0008。")
    doc.add_paragraph("饲养条件：温度 20-26℃，相对湿度 40-70%，12 小时明暗交替，自由摄食饮水，适应期 7 天。")

    doc.add_heading("四、剂量设计与分组", level=2)
    doc.add_paragraph("设溶媒对照组及 50、150、450 mg/kg 三个剂量组，给药途径为灌胃，给药体积 10 mL/kg，连续给药 28 天。")
    doc.add_paragraph("每组雌雄各 10 只，另设卫星组用于恢复期观察，停药后恢复期 4 周。")

    doc.add_heading("五、观察与检测指标", level=2)
    doc.add_paragraph("每日观察一般状态、行为活动及死亡情况；每周测定体重与摄食量一次。")
    doc.add_paragraph("给药结束及恢复期结束进行血液学、血液生化检查，解剖称量主要脏器重量并计算脏器系数，取主要脏器进行组织病理学检查。")

    doc.add_heading("六、结果", level=2)
    doc.add_paragraph("试验期间各组动物均无死亡，一般状态未见明显异常。")
    doc.add_paragraph("450 mg/kg 组动物自给药第 2 周起体重增长减慢，摄食量轻度下降，停药后逐渐恢复。")
    doc.add_paragraph("450 mg/kg 组血液生化显示丙氨酸氨基转移酶（ALT）较对照组升高约 2.3 倍，总胆红素轻度升高。")
    doc.add_paragraph("组织病理学检查可见 450 mg/kg 组肝小叶中心性肝细胞肥大，伴轻度脂肪变性；停药恢复期 4 周后上述改变基本恢复。")
    doc.add_paragraph("50 mg/kg 与 150 mg/kg 组各项指标与对照组比较未见明显差异。")

    doc.add_heading("七、结论", level=2)
    doc.add_paragraph("在本试验条件下，XY-101 对 SD 大鼠灌胃给药 28 天的无毒反应剂量（NOAEL）为 150 mg/kg，主要靶器官为肝脏，毒性反应在停药后具有可逆性。")

    path = MAT / "XY-101_原始资料.docx"
    doc.save(str(path))
    return path


def make_template() -> Path:
    TPL.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.styles["Normal"].font.name = "宋体"
    doc.styles["Normal"].font.size = Pt(11)

    h = doc.add_heading("药物重复给药毒性试验报告", level=0)
    h.alignment = 1
    p = doc.add_paragraph("报告编号：")
    _hl(p, "填写报告编号")
    p = doc.add_paragraph("试验机构：")
    _hl(p, "填写试验机构全称")

    doc.add_heading("1 摘要", level=1)
    p = doc.add_paragraph("目的：评价")
    _hl(p, "受试物名称")
    p.add_run("在")
    _hl(p, "动物种属品系")
    p.add_run("中重复给药的毒性反应及其可逆性。")
    p = doc.add_paragraph("方法：设")
    _hl(p, "剂量组设置")
    p.add_run("，经")
    _hl(p, "给药途径")
    p.add_run("连续给药")
    _hl(p, "给药周期")
    p.add_run("，每组")
    _hl(p, "每组动物数")
    p.add_run("只，设恢复期")
    _hl(p, "恢复期时长")
    p.add_run("。")
    p = doc.add_paragraph("结果：")
    _hl(p, "主要毒性发现，需写明剂量-效应关系与可逆性")
    p = doc.add_paragraph("结论：")
    _hl(p, "试验结论与NOAEL")

    doc.add_heading("2 受试物与对照品", level=1)
    p = doc.add_paragraph("受试物名称：")
    _hl(p, "受试物名称")
    p = doc.add_paragraph("生产批号：")
    _hl(p, "生产批号")
    p = doc.add_paragraph("性状与纯度：")
    _hl(p, "性状、纯度")

    doc.add_heading("3 试验动物与饲养管理", level=1)
    p = doc.add_paragraph("种属品系：")
    _hl(p, "种属品系")
    p = doc.add_paragraph("饲养条件与许可证号：")
    _hl(p, "填写饲养条件、生产许可证号")

    doc.add_heading("4 剂量设计与分组", level=1)
    p = doc.add_paragraph("给药途径：")
    _hl(p, "给药途径")
    p = doc.add_paragraph("给药周期：")
    _hl(p, "给药周期")
    p = doc.add_paragraph("剂量设置：")
    _hl(p, "各剂量组与对照组设置")

    doc.add_heading("5 分组方案", level=1)
    table = doc.add_table(rows=3, cols=4)
    table.style = "Table Grid"
    headers = ["组别", "剂量(mg/kg)", "动物数", "主要观察指标"]
    for i, htext in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = ""
        r = cell.paragraphs[0].add_run(htext)
        r.bold = True
    for row_idx in (1, 2):
        cell = table.rows[row_idx].cells[1]
        cell.text = ""
        _hl(cell.paragraphs[0], "填写各组剂量")

    doc.add_heading("6 结果", level=1)
    p = doc.add_paragraph("")
    _hl(p, "简述各组主要观察与病理结果")

    doc.add_heading("7 结论", level=1)
    p = doc.add_paragraph("")
    _hl(p, "结论表述，须给出NOAEL及靶器官判断")

    doc.add_heading("8 报告签署", level=1)
    p = doc.add_paragraph("专题负责人：")
    _hl(p, "签字与日期")

    path = TPL / "重复给药毒性试验报告模板.docx"
    doc.save(str(path))
    return path


if __name__ == "__main__":
    a = make_materials()
    b = make_template()
    print("资料:", a)
    print("模板:", b)
