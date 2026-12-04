# tlegal — Transistor-level legalizer for ASAP7 (SRAM IO 起步)

把 global placement 的結果（可以重疊、不在格點上）變成 **格點上、符合 DRM 間距、
完全滿足 symmetry / mirror / matching / common-centroid / pitch 約束** 的電晶體擺放。
求解器是 OR-Tools CP-SAT（精確解），另有一個與求解器完全獨立的 checker。

```bash
pip install -r requirements.txt
python3 -m tlegal.cli examples/sram_io/flow.yaml -o out/sram_io   # 輸出 json / png / gds
python3 -m pytest -q tests
```

![iocolgrp](docs/iocolgrp.png)

---

## 1. 技術抽象（`tech/asap7.yaml`，數值全部出自 `asap7_drm_201207a.pdf`）

| 項目 | 值 | 來源 |
|---|---|---|
| x 格點 | 1 CPP = 54 nm | GATE.S.1 |
| y 格點 | 1 fin = 27 nm | FIN.S.1 |
| 不同 net 的 diffusion 間 | 2 個 dummy gate（DDB）| ACTIVE.S.2A ≥ 92nm；active 邊距 gate 中心 10+25=35nm → gate-to-gate ≥162 = 3 CPP |
| N↔P 水平 | 2 個 dummy gate | ACTIVE.WELL.S.4 27 + ACTIVE.WELL.EN.1 27 = 54nm → 124nm → 3 CPP |
| 共用 diffusion | 間距 0，必須同高同列 | ACTIVE.AUX.3（不可有 notch）|
| 同型垂直 | 1 fin | ACTIVE.S.1 |
| N↔P 垂直 | 2 fin | 27 + 27 nm |

**SRAM pitch（從 `asap7_sram_0p0` 的 GDS 量出來）**：bitline pair 以 0.27 µm（10 fin）為 pitch、
相鄰交替 MX；`colgrp_x64x4b` = 左 array | `iocolgrp` | 鏡像右 array，4:1 mux → IO pitch
**1.08 µm = 40 fin**。這就是 legalizer 的硬邊界。

## 2. 模型

* 每個 device：整數 `x`（gate slot）、`y`（fin row）、`MY`（S/D 左右順序）、`drain_out`（偶數 finger 時 S 或 D 在外側）。
* 每一對 device 必須滿足其中之一：左/右/上/下 分隔（依類型套 DRM 間距），或 **在同一條 diffusion strip 上**。
  * `merge(i,j)`：i 緊貼 j 左邊、共用一個同 net 的 diffusion（依兩者 orientation 判斷 net）。
  * `chain(i,j)`：同一 strip 但不相鄰，必須由 `merge` 或 `chain(i,k)∧chain(k,j)` 支撐（span 嚴格遞減，不會循環論證）。
    沒有這條規則的話，ABBA 中不相鄰的 A、B 會被錯誤地要求 DDB。
* Macro（已 legalize 的子 block）帶 halo，跨層級間距由 halo + 內部 clearance 推得。
* Tiling：`mirror` 模式下 device 面對的是自己的鏡像 → 邊界 margin = ⌈同型間距/2⌉；`translate` 用最大間距。
  Checker 會實際擺出上下兩個鄰居 tile 來驗證。
* 目標函數：GP 位移 + HPWL（x 權重 ×2 對應 54nm vs 27nm）+ 面積 − diffusion sharing 獎勵。
* **無解時**：每個使用者約束都有一個 enforcement literal，以 assumptions 重新求解取得 core，
  再做 deletion-based 最小化 → 回報「哪幾條約束互相衝突」。

## 3. 約束格式（YAML）

```yaml
name: iocolgrp
netlist: iocolgrp.cdl            # ASAP7 CDL：nfin=, nf=
instances:                       # 子 block → macro；array 沿 tiling 軸重複
  - {name: MUXL, block: prech_ymux, array: {n: 4, axis: y}, pins: [DL, DLB, PCHB]}
region: {height: 40}             # 省略 width → 最小化
tiling: {axis: y, period: 40, mode: mirror}
constraints:
  - {type: symmetry, axis: vertical|horizontal, pairs: [[A,B]], self: [C],
     axis_group: g, axis_at: center|<number>}
  - {type: mirror,  devices: [A,B]}        # 互為 MY 鏡像（S/D 順序相反）
  - {type: match,   devices: [A,B], same_row: true}   # 同 orientation（電流鏡/匹配用）
  - {type: common_centroid, devices: [A,B], pattern: ABBA, axis_group: g, share: auto}
  - {type: align,   axis: x|y, edge: low|center|high, devices: [...]}
  - {type: order,   axis: x|y, devices: [A,B,...]}
  - {type: orient,  devices: [A], my: 0}
  - {type: region|keepout, box: [x0,y0,x1,y1], devices: [...]}
  - {type: share_diffusion, devices: [A,B,...], mode: require|prefer}
```

注意 **mirror 和 match 是相反的要求**：對稱 pair 要 MY 鏡像（奇數 finger 時 S/D 對調），
匹配/電流鏡要同方向。同時要求兩者會被診斷為衝突（見 `test_match_vs_mirror_conflict`）。

## 4. SRAM IO 範例（`examples/sram_io`）

| Block | 內容 | 結果 |
|---|---|---|
| `prech_ymux` | 一個 bitline pair 的 precharge + EQ + read/write mux（7 MOS）| 5 CPP × 10 fin（0.27 × 0.27 µm），BL/BLB 對水平軸對稱 |
| `iocolgrp` | MUXL/MUXR（各 4 個 unit 的 MX array）+ latch SA（ABBA）+ write driver + DL precharge | 20 CPP × 40 fin（1.08 × 1.08 µm），全部對中線對稱，ABBA 為一整條 diffusion |

Pitch 掃描（leaf）：10 fin → 5 CPP，8 → 5，6 → 8，4 → 無解（core = `tiling.y.mirror` + `bl_blb`）。

> 寬度不能直接和 ASAP7 的 `iocolgrp_sram_6t122_v2`（2.078 µm）比：我們只擺 FEOL device，
> 還沒有 routing、MOL、tap、GCUT，電路也是自己寫的教科書拓樸。

## 5. 大型 flat netlist（約 400 個 device、不重複）

精確模型是 O(n²) 個析取 + O(n³) 的 chain，實測 n=100 在 60 秒內就找不到像樣的解。
大型 block 改走「先用圖論化簡，再固定拓樸，最後局部精確」：

| 步驟 | 檔案 | 作法 | 依據 |
|---|---|---|---|
| 約束推論 | `patterns.py` | netlist → device/net 二分圖；VF2 子圖同構找 primitive（cross-coupled pair、diff pair、current mirror…）；由 seed pair 定義 net 對合 σ，沿 σ 傳播出整組對稱 pair 與 self-symmetric device | SubGemini (Ohlrich+ DAC'93)、VF2 (Cordella+ TPAMI'04)、ALIGN (Kunal+ DAC'19)、Charbon+ ICCAD'93、S3DET (Liu+ ASP-DAC'20) |
| 化簡 | `stacks.py` | diffusion graph（net = 頂點、電晶體 = 邊）上的 trail = 一條共用 diffusion 的 strip；對稱群只在半邊建 trail 再鏡像 | Uehara & vanCleemput (IEEE TC'81)、Malavasi & Pandini (TCAD'95)、Basaran & Rutenbar (DAC'96) |
| 高密度起始解 | `pack.py` | 每個對稱群用精確模型解成 symmetry island；island 與其餘物件做 skyline / bottom-left 排列 | Lin, Chang, Lin (TCAD'09) |
| 固定拓樸求解 | `scalable.py` | 每對物件只留 H 或 V 一種關係 → 差分約束（constraint graph）+ 對稱線性等式，沒有析取；pitch 不合時沿 y 方向 critical path 把 V 翻成 H | Liao & Wong (TCAD'83)、sequence pair (Murata+ TCAD'96; Balasa & Lampaert TCAD'00)、Xu+ (ISPD'19) / MAGICAL (ICCAD'19) |
| 局部精修 | `scalable.py` | LNS：每次釋放約 24 個物件之間的關係（完整析取），其餘固定，全域重解；60% 的視窗取自決定寬度的 critical chain | Shaw (CP'98) |

YAML 加 `auto_constraints: {axis: vertical}` 即可用推論取代手寫對稱（見 `examples/sram_io/prech_ymux_auto.yaml`）。
對 `iocolgrp.cdl`，推論結果與手寫的 5 組 pair + 2 個 self-symmetric 完全一致。

### 實驗（合成 netlist：398 device、40% 在對稱 pair、每群 2–6 對、pitch 固定 97 fin，8 核）

Utilization = Σ(每個物件含必要間距的面積 (w+2)(h+1)) / (W·H)。
ASAP7 的 DDB 讓單指 device 的 active 只佔自身 footprint 約 1/4，所以 **active 密度**不可能到 85%，這裡的 85% 指 utilization。

| 流程 | 首個合法解 | 最終寬度 | Utilization | HPWL | 違規 |
|---|---|---|---|---|---|
| flat 精確模型（n=100, 60s）| 60s | 328 CPP（無實用價值）| — | — | 0 |
| GP 拓樸 + LNS（120s）| 2.8s | 125 CPP | 約 38% | 273 µm | 0 |
| GP 拓樸 + LNS（300s）| 4.7s | 103 CPP | 約 46% | 223 µm | 0 |
| **island + skyline + LNS（120s）** | **約 4s** | **56 CPP** | **85%** | 365 µm | 0 |

```bash
python3 bench/scale_scalable.py 120 398 --pack     # 高密度流程
python3 bench/scale_scalable.py 120 398            # GP 拓樸流程
python3 bench/scale_flat.py 50 100                 # 精確模型的極限
```

已知限制：scalable 流程目前只支援 MOS + `symmetry`（垂直軸）/`match`/`mirror`/`orient`；
85% 是靠「island 先排」換來的，HPWL 比鬆的解高約 45%；合成 netlist 的連線是隨機的，
diffusion 共用機會（22 處）遠低於真實電路；85% 以上尚未達成。

## 6. 尚未處理（下一步）

1. **Routing**：格點 A*（M1–M3 EUV 單向、36nm pitch），對稱 net 鏡像繞線、DL/DLB 等長。
2. **漏掉的 DRM 規則**：GCUT（同一 poly column 上下不同 gate net）、WELL.S.1、ACTIVE.LUP.1 tap 距離、同 net 1-dummy break。
3. **Gate 共用**：同 gate net 的 device 對齊同一 poly column（目前只能手動 `align x`）。
4. **規模**：pairwise + chain 是 O(n²)/O(n³)；超過 ~100 device 需改成 constraint-graph + LP，或用 GP 的相對位置剪枝。
5. **真正的 global placer**（ePlace 類解析式），目前 `gp.py` 只是二次式 + rank spreading。
6. 2D common-centroid、dummy device 插入、LDE（LOD/WPE）軟約束。
