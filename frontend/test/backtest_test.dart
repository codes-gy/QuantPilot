import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:quantpilot/features/backtest/data/backtest_repository.dart';
import 'package:quantpilot/features/backtest/domain/backtest.dart';
import 'package:quantpilot/features/backtest/presentation/backtest_result_screen.dart';
import 'package:quantpilot/features/backtest/presentation/backtest_screen.dart';
import 'package:quantpilot/features/strategy/data/strategy_repository.dart';
import 'package:quantpilot/features/strategy/domain/strategy.dart';
import 'package:quantpilot/features/strategy/presentation/strategy_list_screen.dart';

const _coin = Strategy(
  id: 1,
  name: '비트코인 가격 조건',
  symbol: 'KRW-BTC',
  status: StrategyStatus.paused,
  assetClass: AssetClass.crypto,
  entryRule: {'type': 'price_threshold', 'below': 10000},
  maxPositionSize: 2,
  stopLossPct: 0.1,
);

Map<String, dynamic> _run(String status, [Map<String, dynamic> extra = const {}]) => {
      'id': 7,
      'strategy_id': 1,
      'strategy_config': {
        'name': '비트코인 가격 조건',
        'asset_class': 'crypto',
        'symbol': 'KRW-BTC',
        'entry_rule': {'type': 'price_threshold', 'below': 10000},
        'exit_rule': <String, dynamic>{},
        'max_position_size': 2.0,
        'stop_loss_pct': 0.1,
      },
      'interval': '1h',
      'start_at': '2026-01-01T00:00:00',
      'end_at': '2026-01-03T00:00:00',
      'initial_cash': 100000.0,
      'fee_rate': 0.0005,
      'status': status,
      'error': null,
      'created_at': '2026-01-05T00:00:00',
      ...extra,
    };

final _completed = _run('completed', {
  'candle_count': 48,
  'final_equity': 98760.0,
  'total_return': -0.0124,
  'buy_hold_return': 0.02,
  'max_drawdown': 0.0345,
  'closed_trades': 1,
  'win_rate': 0.0,
  'rejected_orders': 2,
  'trades': [
    {
      'entry_at': '2026-01-01T03:00:00',
      'entry_price': 10000.0,
      'quantity': 2.0,
      'fee': 18.8,
      'exit_at': '2026-01-01T09:00:00',
      'exit_price': 8800.0,
      'exit_reason': 'stop_loss',
      'pnl': -2418.8,
    },
    {
      'entry_at': '2026-01-02T03:00:00',
      'entry_price': 9400.0,
      'quantity': 2.0,
      'fee': 9.4,
      'exit_at': null,
      'exit_price': null,
      'exit_reason': null,
      'pnl': null,
    },
  ],
});

/// 정해 둔 응답을 차례로 돌려준다. 마지막 응답은 계속 반복한다.
class _FakeRepository implements BacktestRepository {
  _FakeRepository(this.responses, {this.requestError});

  final List<Object> responses;
  final DioException? requestError;
  final requests = <BacktestRequest>[];
  int fetches = 0;

  @override
  Future<BacktestRun> request(BacktestRequest request) async {
    requests.add(request);
    if (requestError != null) throw requestError!;
    return BacktestRun.fromJson(_run('queued'));
  }

  @override
  Future<BacktestRun> fetch(int id) async {
    final response = responses[fetches < responses.length ? fetches : responses.length - 1];
    fetches++;
    if (response is Exception) throw response;
    return BacktestRun.fromJson(response as Map<String, dynamic>);
  }

  @override
  Future<List<BacktestRun>> fetchAll(int strategyId) async => [];
}

DioException _error(int status, Object? data) {
  final options = RequestOptions(path: '/backtests');
  return DioException(
    requestOptions: options,
    response: Response(requestOptions: options, statusCode: status, data: data),
  );
}

Future<void> _pump(WidgetTester tester, BacktestRepository repo, Widget home, {Size size = const Size(390, 844)}) async {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(
    ProviderScope(
      overrides: [backtestRepositoryProvider.overrideWithValue(repo)],
      child: MaterialApp(home: home),
    ),
  );
  await tester.pump();
  await tester.pump();
}

Future<void> _tapRun(WidgetTester tester) async {
  final button = find.byKey(const ValueKey('backtest-run'));
  await tester.ensureVisible(button);
  await tester.tap(button);
  await tester.pump();
  await tester.pump(const Duration(seconds: 1));
}

void main() {
  testWidgets('requests a backtest and follows it from waiting to result', (tester) async {
    final repo = _FakeRepository([_run('queued'), _run('running'), _completed]);
    await _pump(tester, repo, const BacktestScreen(strategy: _coin));

    await tester.enterText(find.byKey(const ValueKey('field-initial-cash')), '100,000');
    await tester.enterText(find.byKey(const ValueKey('field-fee')), '0.1');
    await _tapRun(tester);

    expect(repo.requests.single.toJson(), containsPair('initial_cash', 100000.0));
    expect(repo.requests.single.toJson()['fee_rate'], closeTo(0.001, 1e-12));
    expect(find.text('차례를 기다리는 중이에요'), findsOneWidget);

    await tester.pump(backtestPollInterval);
    await tester.pump();
    expect(find.text('과거 시세로 계산하는 중이에요'), findsOneWidget);

    await tester.pump(backtestPollInterval);
    await tester.pump();
    expect(find.text('-1.24%'), findsOneWidget);

    await tester.pump(backtestPollInterval * 3);
    expect(repo.fetches, 3, reason: '끝난 뒤에는 더 조회하지 않는다');
  });

  for (final size in const [Size(390, 844), Size(1440, 900)]) {
    testWidgets('shows metrics and trades at ${size.width.toInt()}px', (tester) async {
      await _pump(tester, _FakeRepository([_completed]), const BacktestResultScreen(runId: 7), size: size);

      expect(find.text('-1.24%'), findsOneWidget); // 수익률
      expect(find.text('+2.00%'), findsOneWidget); // 단순 보유
      expect(find.text('3.45%'), findsOneWidget); // 최대 낙폭
      expect(find.text('0% (1건)'), findsOneWidget); // 승률
      expect(find.textContaining('거부된 주문 2건'), findsOneWidget);
      expect(find.textContaining('실제 결과와 달라요'), findsOneWidget);

      await tester.scrollUntilVisible(find.textContaining('보유 중'), 200);
      expect(find.textContaining('손절'), findsWidgets);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('a result without finished trades has no win rate', (tester) async {
    final run = _run('completed', {
      'candle_count': 48, 'final_equity': 100000.0, 'total_return': 0.0, 'buy_hold_return': 0.02,
      'max_drawdown': 0.0, 'closed_trades': 0, 'win_rate': null, 'rejected_orders': 0, 'trades': <dynamic>[],
    });
    await _pump(tester, _FakeRepository([run]), const BacktestResultScreen(runId: 7));
    expect(find.text('끝난 거래 없음'), findsOneWidget);
    await tester.scrollUntilVisible(find.text('이 기간에는 매수 조건에 맞는 때가 없었어요.'), 200);
  });

  testWidgets('a failed run shows the reason from the server', (tester) async {
    final repo = _FakeRepository([
      _run('failed', {'error': '업비트에 없는 마켓이에요: KRW-NOPE'}),
    ]);
    await _pump(tester, repo, const BacktestResultScreen(runId: 7));
    expect(find.text('백테스트에 실패했어요'), findsOneWidget);
    expect(find.text('업비트에 없는 마켓이에요: KRW-NOPE'), findsOneWidget);
  });

  testWidgets('a lost connection while waiting can be retried', (tester) async {
    final repo = _FakeRepository([_run('running'), _error(500, null), _completed]);
    await _pump(tester, repo, const BacktestResultScreen(runId: 7));
    await tester.pump(backtestPollInterval);
    await tester.pump();
    expect(find.text('결과를 불러오지 못했어요'), findsOneWidget);

    await tester.tap(find.text('다시 불러오기'));
    await tester.pump();
    await tester.pump();
    expect(find.text('-1.24%'), findsOneWidget);
  });

  testWidgets('a refused request stays on the form and shows why', (tester) async {
    final repo = _FakeRepository([], requestError: _error(409, {'detail': '이미 진행 중인 백테스트가 있어요.'}));
    await _pump(tester, repo, const BacktestScreen(strategy: _coin));
    await _tapRun(tester);
    expect(find.text('이미 진행 중인 백테스트가 있어요.'), findsOneWidget);
    expect(find.byType(BacktestResultScreen), findsNothing);
  });

  testWidgets('invalid cash or fee is not sent', (tester) async {
    final repo = _FakeRepository([]);
    await _pump(tester, repo, const BacktestScreen(strategy: _coin));
    await tester.enterText(find.byKey(const ValueKey('field-initial-cash')), '0');
    await tester.enterText(find.byKey(const ValueKey('field-fee')), '9');
    await _tapRun(tester);
    expect(repo.requests, isEmpty);
    expect(find.text('0보다 큰 금액을 입력하세요.'), findsOneWidget);
    expect(find.text('0에서 5 사이로 입력하세요.'), findsOneWidget);
  });

  testWidgets('cash above the server limit is explained on the form', (tester) async {
    final repo = _FakeRepository([]);
    await _pump(tester, repo, const BacktestScreen(strategy: _coin));
    await tester.enterText(find.byKey(const ValueKey('field-initial-cash')), '1,000,000,000,001');
    await _tapRun(tester);
    expect(repo.requests, isEmpty);
    expect(find.text('1조 원 이하로 입력하세요.'), findsOneWidget);
  });

  test('default period never exceeds the limit of the interval', () {
    final today = DateTime.utc(2026, 3, 10);
    for (final interval in BacktestInterval.values) {
      final range = interval.defaultRange(today);
      expect(range.end, DateTime(2026, 3, 9), reason: '아직 끝나지 않은 오늘은 빼고 어제까지');
      expect(interval.allows(range), isTrue);
    }
    final start = DateTime(2025, 1, 1);
    expect(BacktestInterval.hour.allows(DateTimeRange(start: start, end: DateTime(2026, 1, 1))), isTrue);
    expect(BacktestInterval.hour.allows(DateTimeRange(start: start, end: DateTime(2026, 1, 2))), isFalse);
  });

  group('strategy menu', () {
    Future<void> open(WidgetTester tester, Strategy strategy) async {
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            strategyListProvider.overrideWith((ref) => [strategy]),
            backtestRepositoryProvider.overrideWithValue(_FakeRepository([])),
          ],
          child: const MaterialApp(home: StrategyListScreen()),
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text(strategy.name));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('action-backtest')));
      await tester.pumpAndSettle();
    }

    testWidgets('opens the backtest screen for a coin strategy', (tester) async {
      await open(tester, _coin);
      expect(find.byType(BacktestScreen), findsOneWidget);
    });

    testWidgets('is disabled with a reason for a stock strategy', (tester) async {
      await open(tester, const Strategy(id: 2, name: '삼성전자', symbol: '005930', status: StrategyStatus.paused));
      expect(find.byType(BacktestScreen), findsNothing);
      expect(find.text('코인 전략만 할 수 있어요.'), findsOneWidget);
    });
  });
}
