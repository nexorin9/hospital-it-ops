# tests/fixtures/

脱敏样例集，供 IMAP 入站、分类器、责任方识别、优先级打分等
测试用。**所有样例均为虚构、不指向任何真实厂商 / 医院 / 患者**；
邮箱域名统一为 `@vendor.invalid` / `@example-hospital.invalid`。

## 目录结构

```
fixtures/
├── README.md             # 本文件
├── mailboxes/            # 邮件入站样例（.eml）
│   ├── 01_联众_HIS_P1.eml … 10_天健_HIS_P3.eml   # 厂商 × 模块 × 优先级 矩阵
│   └── <legacy-5 模 块>.eml                       # 既有真实风格样例
├── mllp/                 # HL7 v2 报文样例（.hl7）
├── fhir/                 # FHIR R4 资源样例
└── ocr/                  # 截图 OCR 样例（.png）
```

## 邮件样例 · 厂商 × 模块 × 优先级矩阵

下列 10 条 **编号邮件** 用于覆盖 **5 家厂商 × 5 个模块 × 4 个
优先级** 的最小矩阵（含 / 不含截图附件 × 含 / 不含签名档）。
与既有 5 条 legacy 样例（his_pricelist / emr_template /
pacs_exam / lis_critical_value / insurance_interface 等）共同
构成全量入站样例池（legacy 样例继续被既有 E2E / 幂等测试
引用，请勿删除或重命名）。

| # | 文件名 | Message-ID | 厂商 | 模块 | 优先级 | 截图 | 签名档 | 关键场景 |
|---|--------|-----------|------|------|--------|------|--------|----------|
| 01 | `01_联众_HIS_P1.eml` | `<lianzhong-his-pricelist-2026q4-001@vendor.invalid>` | 联众 | HIS | P1 | ✗ | ✗ | 价表同步偶发失败 3%，错误率告警 |
| 02 | `02_嘉和_EMR_P0.eml` | `<jiahe-emr-template-2026-001@vendor.invalid>` | 嘉和 | EMR | P0 | ✓ | ✓ | 心内科模板无法保存（带 7×24 签名档） |
| 03 | `03_卫宁_PACS_P2.eml` | `<weining-pacs-storage-2026-001@vendor.invalid>` | 卫宁 | PACS | P2 | ✗ | ✓ | 影像存储扩容完成回执 |
| 04 | `04_创业_LIS_P1.eml` | `<chuangye-lis-critical-2026-001@vendor.invalid>` | 创业 | LIS | P1 | ✓ | ✗ | 危急值推送告警失败（带抓包截图） |
| 05 | `05_天健_医保_P0.eml` | `<tianjian-insurance-iface-2026-001@vendor.invalid>` | 天健 | 医保 | P0 | ✗ | ✓ | 医保接口大面积超时，门诊收费投诉 |
| 06 | `06_联众_EMR_P3.eml` | `<lianzhong-emr-dict-2026-001@vendor.invalid>` | 联众 | EMR | P3 | ✗ | ✗ | 病历首页字典月度更新预告 |
| 07 | `07_嘉和_PACS_P1.eml` | `<jiahe-pacs-crash-2026-001@vendor.invalid>` | 嘉和 | PACS | P1 | ✓ | ✓ | 阅片终端间歇崩溃（带错误截图） |
| 08 | `08_卫宁_LIS_P2.eml` | `<weining-lis-barcode-2026-001@vendor.invalid>` | 卫宁 | LIS | P2 | ✗ | ✗ | 标本条码规则 Code 39 → Code 128 升级 |
| 09 | `09_创业_医保_P0.eml` | `<chuangye-insurance-drg-2026-001@vendor.invalid>` | 创业 | 医保 | P0 | ✓ | ✓ | DRG 分组规则 CHS-DRG 3.2 升级 |
| 10 | `10_天健_HIS_P3.eml` | `<tianjian-his-dict-2026-001@vendor.invalid>` | 天健 | HIS | P3 | ✗ | ✗ | 字典季度推送预告（ICD-10） |

### 矩阵覆盖验证

- **5 厂商**：联众 (01, 06)、嘉和 (02, 07)、卫宁 (03, 08)、创业 (04, 09)、天健 (05, 10)
- **5 模块**：HIS (01, 10)、EMR (02, 06)、PACS (03, 07)、LIS (04, 08)、医保 (05, 09)
- **4 优先级**：P0 (02, 05, 09)、P1 (01, 04, 07)、P2 (03, 08)、P3 (06, 10)
- **截图**：含 02 / 04 / 07 / 09，无 01 / 03 / 05 / 06 / 08 / 10
- **签名档**：含 02 / 03 / 05 / 07 / 09，无 01 / 04 / 06 / 08 / 10

## 邮件样例 · 既有 5 条 legacy（保留）

下列样例由前序任务沉淀，继续被 `test_idempotent_intake.py` 与
`test_e2e_imap_to_report.py` 引用，**不得删除 / 重命名**。

| 文件名 | Message-ID | 主题 | 模块 | 优先级 | 备注 |
|--------|-----------|------|------|--------|------|
| `his_pricelist.eml` | `<his-pricelist-2026q1-001@example-hospital.invalid>` | HIS 价表 2026-Q1 调整通知 | HIS | P1 | canonical（内部发起） |
| `emr_template.eml` | `<emr-template-2026-001@example-hospital.invalid>` | 电子病历 模板无法打开 | EMR | P0 | canonical（内部发起） |
| `pacs_exam.eml` | `<pacs-exam-2026-001@example-hospital.invalid>` | PACS 阅片 影像加载慢 | PACS | P1 | canonical（内部发起） |
| `lis_critical_value.eml` | `<lis-critical-2026-001@example-hospital.invalid>` | LIS 危急值告警失败 - 血钾 | LIS | P0 | canonical（内部发起） |
| `insurance_interface.eml` | `<insurance-iface-2026-001@example-hospital.invalid>` | 医保接口 调用超时 | 医保 | P0 | canonical（内部发起） |
| `pharmacy_inventory.eml` | `<pharmacy-inventory-2026-001@example-hospital.invalid>` | 药房库存盘点系统异常 | HIS | P2 | edge（内部发起） |
| `pacs_screenshot_attachment.eml` | `<pacs-screenshot-2026-001@example-hospital.invalid>` | PACS 阅片终端报错截图（带附件） | PACS | P1 | edge（带 PNG 附件） |
| `oasis_long_signature.eml` | `<oasis-login-2026-001@example-hospital.invalid>` | OA 协同办公系统登录异常 | OA | P2 | edge（长签名档） |
| `network_outage.eml` | `<network-outage-2026-001@example-hospital.invalid>` | 住院部 12 楼网络中断 | 基础设施 | P0 | edge（基础设施类） |
| `duplicate_subject.eml` | `<his-pricelist-2026q1-001-followup@example-hospital.invalid>` | HIS 价表 2026-Q1 调整通知（同 Subject 追加） | HIS | P1 | edge（重复主题） |

## 脱敏约定

- **邮箱域名**：发送方统一为 `@vendor.invalid` 或
  `@example-hospital.invalid`；不存在真实可投递的收件人。
- **电话号码**：所有内线 / 移动电话均写为 `+86-XXX-XXXX-XXXX`
  或 `分机 NNNN` 形式，不出现真实 11 位手机号。
- **患者标识**：写为「脱敏样例 N」「患者标识已脱敏」等占位，
  不出现真实姓名、身份证号、住院号。
- **医院标识**：写为「贵院」「院方」等代称，不写具体医院名。
- **错误码**：写为 `HISC-503-A` / `E_EMR_TPL_VALIDATE_0041` /
  `W-PACS-STORE-RO` / `CY-LIS-ALERT-503` / `TJ-INS-SVC-503-UPSTREAM`
  等**虚构的、与厂商公开 API 错误码风格一致但内容虚构**的代号。
- **附件图片**：所有截图附件均为最小 1×1 透明 PNG（base64
  `iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=`），
  不出现任何真实错误画面。
