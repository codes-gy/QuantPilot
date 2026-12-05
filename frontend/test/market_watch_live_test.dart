import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:quantpilot/core/di/providers.dart';
import 'package:quantpilot/core/network/ws_client.dart';
import 'package:quantpilot/features/market_watch/data/market_watch_repository.dart';
import 'package:quantpilot/features/market_watch/presentation/market_watch_screen.dart';
import 'package:quantpilot/features/strategy/data/strategy_repository.dart';
import 'package:quantpilot/features/strategy/domain/strategy.dart';
import 'package:quantpilot/features/strategy/presentation/strategy_list_screen.dart';
import 'package:web_socket_channel/web_socket_channel.dart';

import 'support/fake_market_repository.dart';

/// 서버의 /ws/live 대신 테스트가 메시지를 밀어 넣는 채널.
class _FakeChannel implements WebSocketChannel {
  final incoming = StreamController<dynamic>();

  @override
  Stream get stream => incoming.stream;

  @override
  int? get closeCode => null;

  @override
  WebSocketSink get sink => _FakeSink();

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class _FakeSink implements WebSocketSink {
  @override
  Future close([int? closeCode, String? closeReason]) async {}

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class _OneStrategyRepository implements StrategyRepository {
  @override
  Future<List<Strategy>> fetchAll() async => const [
        Strategy(
          id: 1,
          name: '삼성 저가매수',
          symbol: '005930',
          status: StrategyStatus.active,
          assetClass: AssetClass.krStock,
          entryRule: {'type': 'price_threshold', 'below': 7000},
          exitRule: {'type': 'price_threshold', 'above': 7500},
          maxPositionSize: 1,
          stopLossPct: 0.03,
        ),
      ];

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

Map<String, dynamic> _price(String symbol, num price) =>
    {'type': 'price', 'asset_class': 'kr_stock', 'symbol': symbol, 'price': price, 'volume': 1, 'timestamp': 1.0};

void main() {
  late _FakeChannel channel;
  late LiveWsClient client;

  setUp(() {
    channel = _FakeChannel();
    client = LiveWsClient(readToken: () async => 'jwt', connector: (_) => channel);
  });

  Future<void> pump(WidgetTester tester, Widget home) async {
    await client.connect();
    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          liveWsClientProvider.overrideWithValue(client),
          strategyRepositoryProvider.overrideWithValue(_OneStrategyRepository()),
          marketWatchRepositoryProvider.overrideWithValue(FakeMarketRepository()),
        ],
        child: MaterialApp(home: home),
      ),
    );
    await tester.pump();
  }

  testWidgets('market watch shows the latest price pushed over /ws/live', (tester) async {
    await pump(tester, const MarketWatchScreen(symbol: '005930'));
    expect(find.text('시세 대기 중'), findsOneWidget);

    channel.incoming.add(jsonEncode(_price('000660', 1)));  // 다른 종목은 무시
    channel.incoming.add(jsonEncode(_price('005930', 70049)));
    await tester.pump();
    await tester.pump();
    expect(find.text('70,049'), findsOneWidget);

    channel.incoming.add(jsonEncode(_price('005930', 70100)));
    await tester.pump();
    await tester.pump();
    expect(find.text('70,100'), findsOneWidget);
  });

  testWidgets('strategy actions open the live price screen for its symbol', (tester) async {
    await pump(tester, const StrategyListScreen());
    await tester.pumpAndSettle();
    await tester.tap(find.text('삼성 저가매수'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('action-live-price')));
    // 시세를 기다리는 동안 진행 표시가 계속 돌아서 pumpAndSettle 대신 화면 전환 시간만큼 진행한다.
    await tester.pump();
    await tester.pump(const Duration(seconds: 1));
    expect(find.byType(MarketWatchScreen), findsOneWidget);
    expect(find.text('005930'), findsOneWidget);
  });
}
