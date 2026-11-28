# 单验证者离线结算 API（FastAPI + SQLite）

模拟单验证者的合成质押 / 部分解押 / 罚没结算。**所有金额均为代币最小单位的非负整数**，
模拟块高只能前进。罚没即使在解押单等待付款期间"迟到"登记，仍可扣减该单据的本金。

## 业务规则

### 块高
- 初始块高为 `0`，只能前进；回退请求返回 `400`，状态不变。
- 质押、解押、罚没登记都以**当前块**为发生块。

### 质押单（stake）
- 在当前块录入，从录入块起生效。
- 部分解押的部分从**申请块**起退出质押（在押余额立即减少）。
- 解押申请额不得超过该质押单当前在押余额。

### 解押单（unstake ticket）
- 申请后第 **5** 个块可兑付：`payable_block = applied_block + 5`。
- 提前兑付返回 `400`，**余额照旧不变**。
- 一张单只能兑付一次；重复兑付返回 `409`。被迟到罚没扣到 0 的单据仍会兑付一次（实付 0）。
- 兑付结果（实付额、兑付块）持久化在 SQLite，重启后仍可查。

### 罚没（slash）
- 首次登记窗口：**故障块后的第 1～5 块**（含边界），即 `1 <= current_block - fault_block <= 5`。
- 提交内容：故障块 `fault_block`、罚没编号 `slash_uid`、整数百分比 `percent ∈ [1,100]`。
- **同号同内容重报**：返回首次登记时缓存的原始结果（幂等，不重复扣款）。
- **同号改报**（故障块或百分比不同）：返回 `409` 退回，原记录不受影响。
- 每笔罚没按**原质押单**逐单计算：
  1. 基数 = 该质押单故障块在押部分的当前余额
     = 当前在押余额
       + 申请块 **晚于** 故障块、且尚未兑付的解押单待付余额
       （申请块 ≤ 故障块的解押部分在故障时已退出质押，不计入；故障块之后新录入的质押单也不计入）。
  2. 罚没额 = `基数 × percent // 100`，**向下取整**，逐单取整后求和。
  3. 扣减顺序：先按解押单**申请顺序**（id 升序）扣受罚的待付余额；扣不完的部分再扣在押余额。
- 多笔罚没可累计；后一笔以扣减后的当前余额重新计算基数。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET`  | `/health` | 健康检查 |
| `GET`  | `/state` | 当前块高与各科目总额 |
| `POST` | `/blocks/advance` | 推进块高 `{"to_block": n}` |
| `POST` | `/stakes` | 录入质押单 `{"amount": int}` |
| `GET`  | `/stakes` | 全部质押单及当前在押余额 |
| `POST` | `/unstakes` | 申请部分解押 `{"stake_id": int, "amount": int}` |
| `GET`  | `/unstakes` | 全部解押单（可 `?stake_id=` 过滤） |
| `GET`  | `/unstakes/{id}` | 凭单查应付（`pending_pay`）/ 已付（`paid`） |
| `POST` | `/unstakes/{id}/pay` | 兑付（到块才可付，仅一次） |
| `POST` | `/slashes` | 登记罚没 `{"slash_uid","fault_block","percent"}` |
| `GET`  | `/slashes` | 罚没登记列表 |
| `GET`  | `/slashes/{slash_uid}` | 单笔罚没的完整结果（含逐单扣减明细） |

启动后交互式文档：`http://127.0.0.1:8000/docs`（Swagger UI）。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose logs -f
curl http://127.0.0.1:8000/health
```

SQLite 数据库位于命名卷 `settlement-data`（容器内 `/data/settlement.db`），
容器重启后数据保留。停止并清理：

```bash
docker compose down            # 保留数据卷
docker compose down -v         # 连数据卷一起删除
```

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
# 数据库路径可用环境变量覆盖：SETTLEMENT_DB=/path/to/settlement.db
```

## 演示"迟到罚没"的一组请求

一键脚本（需要 `curl`，输出美化可选 `jq`）：

```bash
./scripts/demo.sh
# 或指向远端： BASE_URL=http://host:8000 ./scripts/demo.sh
```

等价的手工请求（时间线：块 10 质押 10000 → 块 12 故障 → 块 13 申请解押 4000
→ 块 14 登记 10% 罚没 → 块 18 兑付）：

```bash
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":10}'
curl -s -X POST localhost:8000/stakes         -H 'Content-Type: application/json' -d '{"amount":10000}'
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":12}'   # 故障
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":13}'
curl -s -X POST localhost:8000/unstakes       -H 'Content-Type: application/json' -d '{"stake_id":1,"amount":4000}'
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":14}'
curl -s -X POST localhost:8000/slashes        -H 'Content-Type: application/json' \
     -d '{"slash_uid":"SL-001","fault_block":12,"percent":10}'
# 基数 10000（在押 6000 + 待付 4000），罚没 1000 全部先扣待付单：
#   解押单 pending_pay 4000 -> 3000，在押余额保持 6000
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":17}'
curl -s -X POST localhost:8000/unstakes/1/pay   # 400 提前兑付被退回
curl -s -X POST localhost:8000/blocks/advance -H 'Content-Type: application/json' -d '{"to_block":18}'
curl -s -X POST localhost:8000/unstakes/1/pay   # 实付 3000（原面额 4000）
curl -s      localhost:8000/unstakes/1          # 查应付/已付
```

`scripts/requests.http` 内含同组请求的 REST Client 版本。

## 测试

```bash
python -m unittest discover -s tests -v
```

17 个用例覆盖：块高单调、质押生效/解押退出、解押额度校验、罚没窗口边界、
同号幂等/改报退回、逐单向下取整、待付优先且按申请顺序扣减、待付扣完再扣在押、
故障前已退出部分不受罚、故障后新质押不受罚、提前兑付退回且余额不变、
单据一次性兑付、以及关闭重开连接后的持久化与幂等。

## 目录结构

```
app/
  db.py        # SQLite 连接、表结构、进程锁
  schemas.py   # 请求模型（整数金额校验）
  service.py   # 全部领域规则与事务
  main.py      # FastAPI 路由与错误映射
scripts/demo.sh
tests/test_api.py
Dockerfile, docker-compose.yml, requirements.txt
```

## 设计说明 / 边界约定

- 单验证者、单运营方场景：所有写操作在进程内 `RLock` + SQLite `BEGIN IMMEDIATE`
  单事务中完成，校验与更新之间状态不会变化。
- 解押单是否计入某次罚没基数，只看**申请块与故障块的先后**，与是否已到兑付块无关；
  已兑付单据 `pending_pay=0`，自然无可扣余额。
- 罚没响应中的 `replayed` 字段随首次结果缓存；重报返回的是缓存原文，因此该字段保持首次值。
- 金额单位由调用方约定为最小单位，服务内只做整数运算，杜绝浮点误差。
