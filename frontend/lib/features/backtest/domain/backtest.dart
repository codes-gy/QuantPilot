import 'package:flutter/material.dart' show DateTimeRange;

import '../../strategy/domain/strategy.dart';

enum BacktestStatus { queued, running, completed, failed }

/// 봉 간격. 최대 기간은 백엔드(backtest/service.py의 MAX_DAYS)와 같은 값이다.
enum BacktestInterval {
  fiveMinutes('5m', '5분', maxDays: 31, defaultDays: 14),
  hour('1h', '1시간', maxDays: 366, defaultDays: 90),
  day('1d', '1일', maxDays: 1826, defaultDays: 365);

  const BacktestInterval(this.apiValue, this.label, {required this.maxDays, required this.defaultDays});

  final String apiValue;
  final String label;
  final int maxDays;
  final int defaultDays;

  static BacktestInterval fromApi(String value) => BacktestInterval.values.firstWhere((i) => i.apiValue == value);

  /// 어제(UTC)까지의 기본 기간. [now]는 UTC 시각이다.
  DateTimeRange defaultRange(DateTime now) => DateTimeRange(
        start: DateTime(now.year, now.month, now.day - defaultDays),
        end: DateTime(now.year, now.month, now.day - 1),
      );

  bool allows(DateTimeRange range) => _daysInclusive(range) <= maxDays;
}

/// 서머타임이 있는 지역에서도 날짜 수가 어긋나지 않도록 UTC 날짜로 센다.
int _daysInclusive(DateTimeRange range) {
  final start = DateTime.utc(range.start.year, range.start.month, range.start.day);
  final end = DateTime.utc(range.end.year, range.end.month, range.end.day);
  return end.difference(start).inDays + 1;
}

String formatDate(DateTime d) =>
    '${d.year}-${d.month.toString().padLeft(2, '0')}-${d.day.toString().padLeft(2, '0')}';

String formatDateTime(DateTime d) =>
    '${formatDate(d)} ${d.hour.toString().padLeft(2, '0')}:${d.minute.toString().padLeft(2, '0')}';

/// 0.0123을 "+1.23%"로. [signed]가 false면 부호를 붙이지 않는다.
String formatPercent(double ratio, {bool signed = true}) {
  final text = (ratio * 100).toStringAsFixed(2);
  if (double.parse(text) == 0) return '0.00%';
  return '${signed && ratio > 0 ? '+' : ''}$text%';
}

class BacktestRequest {
  const BacktestRequest({
    required this.strategyId,
    required this.interval,
    required this.range,
    required this.initialCash,
    required this.feeRate,
  });

  final int strategyId;
  final BacktestInterval interval;

  /// UTC 날짜, 양 끝 포함
  final DateTimeRange range;
  final double initialCash;

  /// 0.0005 = 0.05%
  final double feeRate;

  Map<String, dynamic> toJson() => {
        'strategy_id': strategyId,
        'interval': interval.apiValue,
        'start': formatDate(range.start),
        'end': formatDate(range.end),
        'initial_cash': initialCash,
        'fee_rate': feeRate,
      };
}

/// 서버는 UTC 시각을 시간대 표시 없이 보낸다.
DateTime _utc(Object? value) => DateTime.parse('${value as String}Z');

double? _double(Object? value) => (value as num?)?.toDouble();

class BacktestTrade {
  const BacktestTrade({
    required this.entryAt,
    required this.entryPrice,
    required this.quantity,
    required this.fee,
    this.exitAt,
    this.exitPrice,
    this.exitReason,
    this.pnl,
  });

  final DateTime entryAt;
  final double entryPrice;
  final double quantity;
  final double fee;

  /// 끝까지 팔지 않은 거래는 exit 값과 pnl이 null이다.
  final DateTime? exitAt;
  final double? exitPrice;
  final String? exitReason; // stop_loss | exit_rule
  final double? pnl;

  factory BacktestTrade.fromJson(Map<String, dynamic> json) => BacktestTrade(
        entryAt: _utc(json['entry_at']),
        entryPrice: _double(json['entry_price'])!,
        quantity: _double(json['quantity'])!,
        fee: _double(json['fee'])!,
        exitAt: json['exit_at'] == null ? null : _utc(json['exit_at']),
        exitPrice: _double(json['exit_price']),
        exitReason: json['exit_reason'] as String?,
        pnl: _double(json['pnl']),
      );
}

/// 끝난 백테스트의 지표. 비율은 0.01 = 1%.
class BacktestSummary {
  const BacktestSummary({
    required this.candleCount,
    required this.finalEquity,
    required this.totalReturn,
    required this.buyHoldReturn,
    required this.maxDrawdown,
    required this.closedTrades,
    required this.winRate,
    required this.rejectedOrders,
  });

  final int candleCount;
  final double finalEquity;
  final double totalReturn;
  final double buyHoldReturn;
  final double maxDrawdown;
  final int closedTrades;

  /// 끝난 거래가 없으면 null
  final double? winRate;
  final int rejectedOrders;

  factory BacktestSummary.fromJson(Map<String, dynamic> json) => BacktestSummary(
        candleCount: json['candle_count'] as int,
        finalEquity: _double(json['final_equity'])!,
        totalReturn: _double(json['total_return'])!,
        buyHoldReturn: _double(json['buy_hold_return'])!,
        maxDrawdown: _double(json['max_drawdown'])!,
        closedTrades: json['closed_trades'] as int,
        winRate: _double(json['win_rate']),
        rejectedOrders: json['rejected_orders'] as int,
      );
}

class BacktestRun {
  const BacktestRun({
    required this.id,
    required this.status,
    required this.interval,
    required this.startDate,
    required this.endDate,
    required this.initialCash,
    required this.feeRate,
    required this.createdAt,
    required this.strategyName,
    required this.strategySummary,
    this.error,
    this.summary,
    this.trades = const [],
  });

  final int id;
  final BacktestStatus status;
  final BacktestInterval interval;

  /// UTC 날짜, 양 끝 포함
  final DateTime startDate;
  final DateTime endDate;
  final double initialCash;
  final double feeRate;
  final DateTime createdAt;

  /// 실행을 요청했을 때의 전략 설정
  final String strategyName;
  final String strategySummary;
  final String? error;

  /// 끝났을 때만 있다.
  final BacktestSummary? summary;
  final List<BacktestTrade> trades;

  bool get isFinished => status == BacktestStatus.completed || status == BacktestStatus.failed;

  String get period => '${formatDate(startDate)} ~ ${formatDate(endDate)}';

  factory BacktestRun.fromJson(Map<String, dynamic> json) {
    final config = json['strategy_config'] as Map<String, dynamic>;
    final status = BacktestStatus.values.byName(json['status'] as String);
    return BacktestRun(
      id: json['id'] as int,
      status: status,
      interval: BacktestInterval.fromApi(json['interval'] as String),
      startDate: _utc(json['start_at']),
      endDate: _utc(json['end_at']).subtract(const Duration(days: 1)),
      initialCash: _double(json['initial_cash'])!,
      feeRate: _double(json['fee_rate'])!,
      createdAt: _utc(json['created_at']),
      strategyName: config['name'] as String,
      strategySummary: describeRules(
        assetClass: AssetClass.fromApi(config['asset_class'] as String),
        entryRule: config['entry_rule'] as Map<String, dynamic>,
        exitRule: config['exit_rule'] as Map<String, dynamic>,
        quantity: config['max_position_size'] as num,
        stopLossPct: config['stop_loss_pct'] as num,
      ),
      error: json['error'] as String?,
      summary: status == BacktestStatus.completed ? BacktestSummary.fromJson(json) : null,
      trades: [
        for (final t in json['trades'] as List? ?? const []) BacktestTrade.fromJson(t as Map<String, dynamic>),
      ],
    );
  }
}
