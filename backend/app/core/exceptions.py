class QuantPilotError(Exception):
    """모든 도메인 예외의 베이스 클래스."""


class KillSwitchEngagedError(QuantPilotError):
    """비상 정지 스위치가 켜져 있어 주문 제출이 차단됨."""


class RiskLimitExceededError(QuantPilotError):
    """손절/최대 손실 한도 등 리스크 가드에 의해 주문이 거부됨."""


class BrokerAPIError(QuantPilotError):
    """증권사 API 호출 실패 (인증, 레이트리밋, 주문 거부 등)."""


class BrokerOrderStateUnknownError(QuantPilotError):
    """주문 요청이 브로커에 닿았는지(접수됐는지) 알 수 없음 — 응답 대기 중 타임아웃 등.

    BrokerAPIError(확실히 접수되지 않음)와 일부러 상속 관계를 두지 않는다: 이 오류 뒤에
    같은 주문을 다시 보내면 중복 주문이 될 수 있으므로 재시도 대상이 되면 안 된다.
    """


class SymbolNotFoundError(QuantPilotError):
    """증권사/거래소에 없는 종목코드."""


class HistoricalPriceError(QuantPilotError):
    """과거 시세를 가져오지 못함. 메시지는 앱 화면에 그대로 보여 준다."""


class StrategyEvaluationError(QuantPilotError):
    """전략 조건 평가 중 오류."""
