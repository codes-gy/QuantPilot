import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../data/market_watch_repository.dart';

/// 종목의 실시간 시세. 백엔드가 /ws/live로 보내는 `type: price` 메시지(종목당 최대 0.5초에 1건)를 보여준다.
/// 시세는 ingestor가 감시하는 종목(켜진 전략의 종목)만 들어온다.
class MarketWatchScreen extends ConsumerWidget {
  const MarketWatchScreen({super.key, required this.symbol});

  final String symbol;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final tickAsync = ref.watch(priceTickStreamProvider(symbol));

    return Scaffold(
      appBar: AppBar(title: Text(symbol)),
      body: Center(
        child: tickAsync.when(
          data: (tick) => Text(
            _formatPrice(tick.price),
            style: Theme.of(context).textTheme.displayMedium,
          ),
          loading: () => const Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              CircularProgressIndicator(),
              SizedBox(height: 12),
              Text('시세 대기 중'),
              Text('켜진 전략의 종목만 실시간 시세가 들어와요.'),
            ],
          ),
          error: (err, _) => Text('시세 연결 오류: $err'),
        ),
      ),
    );
  }
}

/// 1,000 단위 구분. 1원 미만 가격(일부 코인)은 소수점 넷째 자리까지.
String _formatPrice(double price) {
  if (price < 1) return price.toStringAsFixed(4);
  final digits = price.round().toString();
  final buffer = StringBuffer();
  for (var i = 0; i < digits.length; i++) {
    if (i > 0 && (digits.length - i) % 3 == 0) buffer.write(',');
    buffer.write(digits[i]);
  }
  return buffer.toString();
}
