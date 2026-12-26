"""한국투자증권 REST 주문/계좌 어댑터.

paper(모의투자)와 live(실전투자)는 base_url, app_key/secret, TR_ID 접두어가 전부 달라
동일 클래스를 credential 세트만 바꿔 재사용한다. live 여부와 자격증명은 반드시 factory.py가
골라 생성자로 넘기며, 이 클래스 스스로 TRADING_MODE나 KIS_* 설정을 읽지 않는다 (실수 방지).

주문번호(ODNO)만으로는 정정취소가 불가능하고 한국거래소전송주문조직번호
(KRX_FWDG_ORD_ORGNO)가 함께 필요하다 — 우리 공용 인터페이스(BrokerAdapter)는
broker_order_id 하나만 주고받으므로, place_order가 "{조직번호}:{주문번호}" 형태로
합쳐 반환하고 cancel_order에서 다시 분리한다.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx

from app.core.exceptions import BrokerAPIError, BrokerOrderStateUnknownError, SymbolNotFoundError
from app.core.logging import get_logger
from app.features.broker.base import (
    AssetClass,
    Balance,
    BrokerAdapter,
    OrderRequest,
    OrderResult,
    Quote,
)
from app.features.broker.kis.auth import KISAuth, KISCredentials

logger = get_logger(__name__)

_ORDER_DVSN_LIMIT = "00"  # 지정가
_ORDER_DVSN_MARKET = "01"  # 시장가
_KST = ZoneInfo("Asia/Seoul")
_MAX_BALANCE_PAGES = 20


def _kst_today() -> date:
    return datetime.now(tz=_KST).date()


def _kst_date(utc_naive: datetime) -> date:
    """Order.created_at(UTC naive)을 KST 날짜로 바꾼다."""
    return utc_naive.replace(tzinfo=UTC).astimezone(_KST).date()


def _qty(row: dict, field: str) -> float:
    try:
        return float(row.get(field) or 0)
    except ValueError:
        return 0.0


class KISBrokerAdapter(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    def __init__(self, live: bool, credentials: KISCredentials) -> None:
        # 자격증명은 broker.factory.kis_credentials()가 live 여부에 맞춰 골라 넘긴다.
        self._live = live
        creds = credentials
        self._creds = creds
        self._auth = KISAuth(creds, mode_key="live" if live else "paper")
        self._http = httpx.AsyncClient(base_url=creds.base_url, timeout=5.0)

    def _account_parts(self) -> tuple[str, str]:
        """계좌번호는 "종합계좌번호(CANO, 8자리)-계좌상품코드(ACNT_PRDT_CD, 2자리)" 형식으로
        .env에 저장한다 (예: 12345678-01).
        """
        cano, _, prdt_cd = self._creds.account_no.partition("-")
        return cano, prdt_cd

    async def _headers(self, tr_id: str) -> dict:
        token = await self._auth.get_access_token()
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": self._creds.app_key,
            "appsecret": self._creds.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    async def place_order(self, order: OrderRequest) -> OrderResult:
        cano, prdt_cd = self._account_parts()
        if order.side == "buy":
            tr_id = "TTTC0802U" if self._live else "VTTC0802U"
        else:
            tr_id = "TTTC0801U" if self._live else "VTTC0801U"

        ord_dvsn = _ORDER_DVSN_LIMIT if order.order_type == "limit" else _ORDER_DVSN_MARKET
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt_cd,
            "PDNO": order.symbol,
            "ORD_DVSN": ord_dvsn,
            "ORD_QTY": str(int(order.quantity)),
            "ORD_UNPR": str(int(order.price)) if order.price is not None else "0",
        }

        # 오류를 두 가지로 나눈다 (주문 중복을 막기 위해 중요):
        # - BrokerAPIError: 주문이 KIS에 접수되지 않은 게 확실함 (연결 실패, 토큰 실패, rt_cd 거부)
        # - BrokerOrderStateUnknownError: 요청이 KIS에 닿았을 수 있음 (응답 대기 중 오류, 해석 불가 응답)
        # KIS order-cash에는 우리 쪽 멱등성 키(client_order_id)를 실어 보낼 필드가 없어서,
        # 뒤의 경우에 다시 보내면 같은 주문이 두 번 나갈 수 있다 — 호출부는 재전송하지 않는다.
        try:
            headers = await self._headers(tr_id)
        except BrokerAPIError:
            raise
        except Exception as exc:
            raise BrokerAPIError(f"KIS order-cash not sent (auth/header failure): {exc!r}") from exc

        try:
            response = await self._http.post(
                "/uapi/domestic-stock/v1/trading/order-cash",
                headers=headers,
                json=body,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise BrokerAPIError(f"KIS order-cash not sent (connection failed): {exc!r}") from exc
        except httpx.HTTPError as exc:
            raise BrokerOrderStateUnknownError(
                f"KIS order-cash outcome unknown ({order.symbol} {order.side} {order.quantity}): {exc!r}"
            ) from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise BrokerOrderStateUnknownError(
                f"KIS order-cash outcome unknown: unparseable response (HTTP {response.status_code})"
            ) from exc

        rt_cd = data.get("rt_cd") if isinstance(data, dict) else None
        if rt_cd is None:
            raise BrokerOrderStateUnknownError(
                f"KIS order-cash outcome unknown: no rt_cd in response (HTTP {response.status_code})"
            )
        if rt_cd != "0":
            raise BrokerAPIError(f"KIS order-cash failed: {data.get('msg1', response.text)}")

        output = data.get("output") or {}
        if response.status_code != 200 or not output.get("KRX_FWDG_ORD_ORGNO") or not output.get("ODNO"):
            # 접수(rt_cd=0)는 됐는데 주문번호를 모르면 체결 확인을 할 수 없다 — 사람이 확인해야 한다.
            raise BrokerOrderStateUnknownError(
                f"KIS order-cash accepted without order number (HTTP {response.status_code}): {data!r}"
            )
        broker_order_id = f"{output['KRX_FWDG_ORD_ORGNO']}:{output['ODNO']}"
        # order-cash 응답은 접수 확인일 뿐 체결 여부를 포함하지 않는다 — 체결 확인은
        # get_order_fill_status()를 통해 trading/tasks.py의 poll_pending_order_fills가 주기적으로 확인한다.
        return OrderResult(broker_order_id=broker_order_id, status="accepted", raw=data)

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        cano, prdt_cd = self._account_parts()
        org_no, _, odno = broker_order_id.partition(":")
        if not org_no or not odno:
            raise BrokerAPIError(
                f"invalid KIS broker_order_id (expected 'ORGNO:ODNO'): {broker_order_id}"
            )

        tr_id = "TTTC0803U" if self._live else "VTTC0803U"
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt_cd,
            "KRX_FWDG_ORD_ORGNO": org_no,
            "ORGN_ODNO": odno,
            "ORD_DVSN": _ORDER_DVSN_LIMIT,
            "RVSE_CNCL_DVSN_CD": "02",  # 01: 정정, 02: 취소
            "ORD_QTY": "0",
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",  # 잔량 전부 취소
        }

        response = await self._http.post(
            "/uapi/domestic-stock/v1/trading/order-rvsecncl",
            headers=await self._headers(tr_id),
            json=body,
        )
        data = response.json()

        if response.status_code != 200 or data.get("rt_cd") != "0":
            raise BrokerAPIError(f"KIS order-rvsecncl failed: {data.get('msg1', response.text)}")

        return OrderResult(broker_order_id=broker_order_id, status="cancelled", raw=data)

    async def get_order_fill_status(self, broker_order_id: str, ordered_at: datetime | None = None) -> OrderResult:
        """주문체결조회(inquire-daily-ccld)로 주문 상태를 확인한다.

        ordered_at(주문 기록 시각, UTC naive)의 KST 날짜로 조회한다. 예전에는 항상 오늘 날짜로만
        조회해서, 지난 거래일 주문은 결과가 비어 계속 accepted로 남았다.

        상태 해석:
        - 전량 체결 -> filled
        - 거부 수량이 있고 체결 없음 -> rejected / 취소 확인(cncl_yn=Y, cncl_cfrm_qty>0) -> cancelled
        - 지난 거래일 주문의 남은 수량 -> cancelled (국내 주식 주문은 당일만 유효해서 더 체결되지 않는다)
        - 지난 날짜로 조회했는데 주문이 없음 -> unknown (체결 여부를 추측하지 않고 사람이 확인)
        - 체결 수량은 있는데 평균 단가를 모름 -> accepted 유지 (최종 상태로 닫으면 포지션 반영이 빠진다)

        ⚠️ 이 TR(TTTC8001R/VTTC8001R)과 응답 필드명(tot_ccld_qty, ord_qty, avg_prvs, cncl_yn,
        cncl_cfrm_qty, rjct_qty, rmn_qty 등)은 KIS 공식 문서를 기준으로 작성했고 실제 계좌로
        검증하지 못했습니다. 실거래 투입 전 모의투자 계좌로 반드시 먼저 확인해주세요.
        """
        cano, prdt_cd = self._account_parts()
        org_no, _, odno = broker_order_id.partition(":")
        if not org_no or not odno:
            raise BrokerAPIError(
                f"invalid KIS broker_order_id (expected 'ORGNO:ODNO'): {broker_order_id}"
            )

        tr_id = "TTTC8001R" if self._live else "VTTC8001R"
        today = _kst_today()
        order_date = _kst_date(ordered_at) if ordered_at is not None else today
        session_over = order_date < today
        inquiry_date = order_date.strftime("%Y%m%d")
        params = {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt_cd,
            "INQR_STRT_DT": inquiry_date,
            "INQR_END_DT": inquiry_date,
            "SLL_BUY_DVSN_CD": "00",  # 00: 전체(매도+매수)
            "PDNO": "",
            "CCLD_DVSN": "00",  # 00: 전체(체결+미체결)
            "ORD_GNO_BRNO": org_no,
            "ODNO": odno,
            "INQR_DVSN": "00",
            "INQR_DVSN_1": "",
            "INQR_DVSN_3": "00",
            "EXCG_ID_DVSN_CD": "KRX",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

        response = await self._http.get(
            "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            headers=await self._headers(tr_id),
            params=params,
        )
        data = response.json()

        if response.status_code != 200 or data.get("rt_cd") != "0":
            raise BrokerAPIError(f"KIS inquire-daily-ccld failed: {data.get('msg1', response.text)}")

        rows = data.get("output1", [])
        # 우리 주문번호와 같은 행만 쓴다. 다른 주문 행(예: rows[0])을 쓰면 그 주문의 체결이 이 주문의
        # 포지션·손익으로 잘못 반영된다. 앞자리 0 표기 차이는 같은 주문으로 본다.
        wanted = odno.lstrip("0")
        row = next((r for r in rows if str(r.get("odno") or "").lstrip("0") == wanted), None)
        if row is None:
            if session_over:
                logger.warning(
                    "KIS order %s not found in %s inquiry; marking unknown for manual check",
                    broker_order_id, inquiry_date,
                )
                return OrderResult(broker_order_id=broker_order_id, status="unknown", raw=data)
            # 이 시각 기준으로 아직 조회 결과가 없다 — 접수 상태 그대로 유지 (에러 아님)
            return OrderResult(broker_order_id=broker_order_id, status="accepted", raw=data)

        filled_qty = _qty(row, "tot_ccld_qty")
        ord_qty = _qty(row, "ord_qty")
        avg_price = None
        if filled_qty > 0:
            avg_price = _qty(row, "avg_prvs") or (_qty(row, "tot_ccld_amt") / filled_qty) or None

        if filled_qty > 0 and avg_price is None:
            logger.warning("KIS order %s filled %s without average price; retrying next poll", broker_order_id, filled_qty)
            return OrderResult(broker_order_id=broker_order_id, status="accepted", raw=data)

        if ord_qty > 0 and filled_qty >= ord_qty:
            status = "filled"
        elif _qty(row, "rjct_qty") > 0 and filled_qty <= 0:
            status = "rejected"
        elif row.get("cncl_yn") == "Y" or _qty(row, "cncl_cfrm_qty") > 0 or _qty(row, "rjct_qty") > 0:
            status = "cancelled"
        elif session_over:
            status = "cancelled"  # 지난 거래일 주문의 미체결 잔량은 만료됐다
        elif filled_qty > 0:
            status = "partially_filled"
        else:
            status = "accepted"

        return OrderResult(
            broker_order_id=broker_order_id,
            status=status,
            filled_quantity=filled_qty,
            avg_fill_price=avg_price,
            raw=data,
        )

    async def get_balance(self) -> Balance:
        """주식잔고조회(inquire-balance)를 끝 쪽까지 읽는다. 한 쪽에는 일부 종목만 온다 (실전 50건, 모의 20건).

        호출부는 결과에 없는 종목을 보유하지 않은 것으로 읽는다. 그래서 다 읽지 못했거나 모르는 응답이면
        빈 잔고 대신 BrokerAPIError를 올린다. 연속 조회 규칙(응답 헤더 tr_cont, 본문 ctx_area_*)은 KIS 공식 문서
        기준이며 실제 계좌로 확인하지 못했다.
        """
        cano, prdt_cd = self._account_parts()
        tr_id = "TTTC8434R" if self._live else "VTTC8434R"
        params = {
            "CANO": cano,
            "ACNT_PRDT_CD": prdt_cd,
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "N",
            "INQR_DVSN": "02",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "01",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

        headers = await self._headers(tr_id)
        positions: dict[str, float] = {}
        for _ in range(_MAX_BALANCE_PAGES):
            response = await self._http.get(
                "/uapi/domestic-stock/v1/trading/inquire-balance", headers=headers, params=params
            )
            try:
                data = response.json()
            except ValueError as exc:
                raise BrokerAPIError(
                    f"KIS inquire-balance failed: unparseable response (HTTP {response.status_code})"
                ) from exc
            if response.status_code != 200 or data.get("rt_cd") != "0":
                raise BrokerAPIError(f"KIS inquire-balance failed: {data.get('msg1', response.text)}")
            if not isinstance(data.get("output1"), list):
                raise BrokerAPIError("KIS inquire-balance failed: no output1 in response")

            for holding in data["output1"]:
                quantity = float(holding["hldg_qty"])
                if quantity > 0:
                    positions[holding["pdno"]] = quantity

            if response.headers.get("tr_cont") not in ("F", "M"):  # F, M: 다음 쪽 있음
                cash = float(data["output2"][0]["dnca_tot_amt"]) if data.get("output2") else 0.0
                return Balance(cash=cash, positions=positions)
            headers = {**headers, "tr_cont": "N"}
            params = {
                **params,
                "CTX_AREA_FK100": data.get("ctx_area_fk100", ""),
                "CTX_AREA_NK100": data.get("ctx_area_nk100", ""),
            }
        raise BrokerAPIError(f"KIS inquire-balance failed: more than {_MAX_BALANCE_PAGES} pages")

    async def get_quote(self, symbol: str) -> Quote:
        """주식현재가 시세(FHKST01010100) + 종목명(상품기본조회 CTPF1002R).

        KIS는 없는 종목코드에도 rt_cd=0(정상)으로 응답하고 현재가만 0으로 돌려주므로,
        현재가가 0 이하면 없는 종목으로 본다. 시세 조회 TR은 모의/실전 구분 없이 같다.
        """
        response = await self._http.get(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            headers=await self._headers("FHKST01010100"),
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
        )
        data = response.json()
        if response.status_code != 200 or data.get("rt_cd") != "0":
            raise BrokerAPIError(f"KIS inquire-price failed: {data.get('msg1', response.text)}")

        output = data.get("output") or {}
        price = float(output.get("stck_prpr") or 0)
        if price <= 0:
            raise SymbolNotFoundError(f"종목코드를 찾을 수 없어요: {symbol}")
        change_rate = output.get("prdy_ctrt")

        return Quote(
            symbol=symbol,
            price=price,
            name=await self._stock_name(symbol),
            change_rate=float(change_rate) if change_rate not in (None, "") else None,
        )

    async def _stock_name(self, symbol: str) -> str | None:
        """종목명은 확인용 부가 정보라, 조회에 실패해도 현재가는 그대로 보여준다."""
        try:
            response = await self._http.get(
                "/uapi/domestic-stock/v1/quotations/search-stock-info",
                headers=await self._headers("CTPF1002R"),
                params={"PRDT_TYPE_CD": "300", "PDNO": symbol},
            )
            data = response.json()
        except (httpx.HTTPError, ValueError):
            logger.warning("KIS stock name lookup failed for %s", symbol)
            return None
        if data.get("rt_cd") != "0":
            return None
        return (data.get("output") or {}).get("prdt_abrv_name") or None
