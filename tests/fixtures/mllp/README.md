# MLLP 报文测试夹具

`tests/fixtures/mllp/` 下的 `.hl7` 文件是 MLLP 集成与 HL7 v2 解析器测试的**唯一真源样例**。每条报文都是脱敏的、合法的，涵盖日常值守中真正会遇到的 4 类消息、Z 段自定义、编码异常与解析失败。

## 命名规则

`{NN}_{type}_{scenario}_{status}.hl7`

- `NN` — 序号，01–10
- `type` — `orm_o01` / `oml_o21` / `oru_r01` / `ack`
- `scenario` — 场景短描述（如 `basic` / `with_z` / `critical_with_z` / `gbk_encoded` / `missing_msh10` / `z_malformed`）
- `status` — 报文**语义**状态：
  - `success` — 解析成功，可被路由到正常工单
  - `failed` — 解析失败，应进入 `dead_letter` 表
  - `unknown` — 结构合法但语义模糊（如 GBK 编码在 UTF-8 视角下产生替换字符），需人工判断

## 报文标签表

| # | 文件 | type | trigger | status | has_z_segment | message_id | 用途 |
|---|------|------|---------|--------|---------------|------------|------|
| 01 | `01_orm_o01_basic_success.hl7` | ORM | O01 | success | 否 | MSG0001 | 基线 ORM^O01：门诊医嘱 CBC |
| 02 | `02_orm_o01_with_z_success.hl7` | ORM | O01 | success | 是（ZHIS / ZPRIORITY） | MSG0004 | ORM^O01 + 院内 ZHIS 扩展（自费/优先） |
| 03 | `03_orm_o01_z_malformed_failed.hl7` | ORM | O01 | failed | 是（结构破坏） | MSG0005 | Z 段只有 `ZBAD` 无字段 → ZSegmentError |
| 04 | `04_orm_o01_missing_msh10_failed.hl7` | ORM | O01 | failed | 否 | （空） | MSH-10 缺失 → HL7ParseError |
| 05 | `05_orm_o01_gbk_encoded_unknown.hl7` | ORM | O01 | unknown | 否 | MSG0009 | 患者姓名为 GBK 字节；UTF-8 视角下结构合法但语义模糊 |
| 06 | `06_oml_o21_basic_success.hl7` | OML | O21 | success | 否 | MSG0003 | 基线 OML^O21：检验申请（LIPID 血脂） |
| 07 | `07_oru_r01_basic_success.hl7` | ORU | R01 | success | 否 | MSG0002 | 基线 ORU^R01：检验结果（GLU 血糖） |
| 08 | `08_oru_r01_critical_with_z_success.hl7` | ORU | R01 | success | 是（ZCRIT） | MSG0006 | ORU^R01 + 危急值（K 6.8 / Na 120） + ZCRIT 升级段 |
| 09 | `09_oru_r01_with_z_success.hl7` | ORU | R01 | success | 是（ZINSTRUMENT / ZCALLBACK） | MSG0007 | ORU^R01 + 厂商元数据（仪器 / 回调科室） |
| 10 | `10_ack_response_success.hl7` | ACK | — | success | 否 | ACK0001 | MSA\|AA 应答，对应 MSG0001 |

## 状态分布

- success: 8（01, 02, 06, 07, 08, 09, 10；05 在正确解码下也是 success）
- failed: 2（03, 04）
- unknown: 1（05，编码语义模糊）

## 行尾约定

- 除 05 之外，所有报文使用 **LF（`\n`）** 行尾
- 05（GBK 编码）保持单行无 `\n` —— 因为是 GBK 字节视角下的"一行整报"
- HL7 解析器与 MLLP 客户端都按 `\r` 或 `\n` 切分段落（见 `itops.channel.hl7`），两端兼容

## 配套工具

- `mock_server.py` — 线程化 MLLP 模拟服务端，可指定返回 `AA` / `ae` / `silent` 模式，供 `tests/test_mllp.py` 用
- `__init__.py` — Python 包标识，使 `from tests.fixtures.mllp.mock_server import ...` 可解析
- `__pycache__/` — pytest 运行时生成，可清理

## 如何新增报文

1. 下一个编号 `11_xxx_yyy_zzz.hl7`
2. 写完整 MSH 行（含唯一的 MSH-10 message_id，避免与现有 10 条冲突）
3. 在本 README 的标签表里追加一行
4. 在 `tests/test_hl7_parser.py::test_fixtures_include_all_required_scenarios` 的 `required` 集合里同步加入文件名
5. 在 `tests/test_hl7_parser.py` 或 `tests/test_mllp.py` 中加入针对新报文的断言（建议同时覆盖 `safe_parse` 路径）

## 反例 / 边界

- 故意制造的失败：03（Z 段破坏）、04（MSH-10 缺失）— 任何修改这两条报文使其变为"成功"都会破坏 `test_fixtures_directory_has_ten_files` / `_include_all_required_scenarios` 之外的 5 个独立断言
- 故意制造的歧义：05（GBK）— 验证解析器在 `gb18030` 解码下能恢复字段，在 UTF-8 替换字符下不会崩溃
