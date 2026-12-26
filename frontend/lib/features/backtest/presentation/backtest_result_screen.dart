import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../strategy/domain/strategy.dart' show formatKrw;
import '../data/backtest_repository.dart';
import '../domain/backtest.dart';
import 'backtest_screen.dart' show backtestMaxWidth;

/// 백테스트 하나의 진행 상황과 결과. 끝날 때까지 자동으로 다시 조회한다.
class BacktestResultScreen extends ConsumerWidget {
  const BacktestResultScreen({super.key, required this.runId});

  final int runId;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final state = ref.watch(backtestRunProvider(runId));
    return Scaffold(
      appBar: AppBar(title: const Text('백테스트 결과')),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: backtestMaxWidth),
          child: state.when(
            // 조회가 중간에 실패하면 멈춘 진행 표시 대신 오류를 보여준다.
            skipError: false,
            data: (run) => switch (run.status) {
              BacktestStatus.queued => _Progress(title: '차례를 기다리는 중이에요', run: run),
              BacktestStatus.running => _Progress(title: '과거 시세로 계산하는 중이에요', run: run),
              BacktestStatus.failed => _Message(
                  icon: Icons.error_outline,
                  title: '백테스트에 실패했어요',
                  detail: run.error ?? '',
                  action: FilledButton(
                    onPressed: () => Navigator.of(context).maybePop(),
                    child: const Text('돌아가기'),
                  ),
                ),
              BacktestStatus.completed => _Result(run: run, summary: run.summary!),
            },
            loading: () => const CircularProgressIndicator(),
            error: (_, _) => _Message(
              icon: Icons.cloud_off,
              title: '결과를 불러오지 못했어요',
              detail: '백테스트는 서버에서 계속 진행돼요. 연결을 확인하고 다시 불러오세요.',
              action: FilledButton(
                onPressed: () => ref.invalidate(backtestRunProvider(runId)),
                child: const Text('다시 불러오기'),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _Message extends StatelessWidget {
  const _Message({required this.icon, required this.title, required this.detail, required this.action});

  final IconData icon;
  final String title;
  final String detail;
  final Widget action;

  @override
  Widget build(BuildContext context) {
    return SingleChildScrollView(
      padding: const EdgeInsets.all(32),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 48, color: Theme.of(context).colorScheme.error),
          const SizedBox(height: 16),
          Text(title, style: Theme.of(context).textTheme.titleMedium, textAlign: TextAlign.center),
          const SizedBox(height: 8),
          Text(detail, textAlign: TextAlign.center),
          const SizedBox(height: 24),
          action,
        ],
      ),
    );
  }
}

class _Progress extends StatelessWidget {
  const _Progress({required this.title, required this.run});

  final String title;
  final BacktestRun run;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.all(32),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          const CircularProgressIndicator(),
          const SizedBox(height: 24),
          Text(title, style: Theme.of(context).textTheme.titleMedium, textAlign: TextAlign.center),
          const SizedBox(height: 8),
          Text(
            '${run.strategyName}\n${run.period}, ${run.interval.label} 봉\n화면을 나가도 계속 진행돼요.',
            textAlign: TextAlign.center,
          ),
        ],
      ),
    );
  }
}

/// 대시보드의 오늘 손익과 같게 이익은 파랑, 손실은 빨강. 어두운 화면에서는 밝은 색으로 바꿔 읽히게 한다.
Color? _signColor(BuildContext context, double value) {
  if (value == 0) return null;
  final dark = Theme.of(context).brightness == Brightness.dark;
  if (value > 0) return dark ? Colors.blue.shade200 : Colors.blue.shade700;
  return dark ? Colors.red.shade200 : Colors.red.shade700;
}

class _Result extends StatelessWidget {
  const _Result({required this.run, required this.summary});

  final BacktestRun run;
  final BacktestSummary summary;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final s = summary;
    final winRate = s.winRate;
    final metrics = [
      ('수익률', formatPercent(s.totalReturn), _signColor(context, s.totalReturn)),
      ('같은 수량을 계속 보유했다면', formatPercent(s.buyHoldReturn), _signColor(context, s.buyHoldReturn)),
      ('최대 낙폭', formatPercent(s.maxDrawdown, signed: false), null),
      (
        '승률',
        winRate == null ? '끝난 거래 없음' : '${(winRate * 100).toStringAsFixed(0)}% (${s.closedTrades}건)',
        null,
      ),
    ];

    return ListView.builder(
      padding: const EdgeInsets.all(16),
      itemCount: run.trades.length + 1,
      itemBuilder: (context, i) {
        if (i > 0) return _TradeTile(trade: run.trades[i - 1]);
        return Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(run.strategyName, style: theme.textTheme.titleLarge),
            const SizedBox(height: 4),
            Text(run.strategySummary),
            Text('${run.period}, ${run.interval.label} 봉 ${formatKrw(s.candleCount)}개'),
            const SizedBox(height: 16),
            LayoutBuilder(
              builder: (context, constraints) {
                final columns = constraints.maxWidth >= 700 ? 4 : 2;
                final width = (constraints.maxWidth - 8 * (columns - 1)) / columns;
                return Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    for (final (label, value, color) in metrics)
                      SizedBox(width: width, child: _Metric(label: label, value: value, color: color)),
                  ],
                );
              },
            ),
            const SizedBox(height: 16),
            Text(
              '투자금 ${formatKrw(run.initialCash)}원, 마지막 평가 금액 ${formatKrw(s.finalEquity.round())}원, '
              '수수료 ${formatPercent(run.feeRate, signed: false)}',
            ),
            if (s.rejectedOrders > 0)
              Text('거부된 주문 ${s.rejectedOrders}건 (투자금 부족이나 최소 주문 금액 미만)'),
            const SizedBox(height: 8),
            Text(
              '봉이 끝난 가격으로 판단하고 다음 봉 시작 가격에 체결한 계산이에요. 봉 중간의 움직임과 '
              '슬리피지는 넣지 않아 실제 결과와 달라요.',
              style: theme.textTheme.bodySmall,
            ),
            const SizedBox(height: 24),
            Text('거래 목록', style: theme.textTheme.titleMedium),
            if (run.trades.isEmpty)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 16),
                child: Text('이 기간에는 매수 조건에 맞는 때가 없었어요.'),
              ),
          ],
        );
      },
    );
  }
}

class _Metric extends StatelessWidget {
  const _Metric({required this.label, required this.value, this.color});

  final String label;
  final String value;
  final Color? color;

  @override
  Widget build(BuildContext context) {
    final textTheme = Theme.of(context).textTheme;
    return Card(
      margin: EdgeInsets.zero,
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            // 이름이 두 줄이거나 글꼴이 달라도 카드 높이가 같도록 높이를 정해 둔다.
            SizedBox(height: 36, child: Text(label, style: textTheme.bodySmall)),
            SizedBox(
              height: 32,
              child: FittedBox(
                fit: BoxFit.scaleDown,
                child: Text(value, style: textTheme.titleLarge?.copyWith(color: color)),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _TradeTile extends StatelessWidget {
  const _TradeTile({required this.trade});

  final BacktestTrade trade;

  @override
  Widget build(BuildContext context) {
    final t = trade;
    final pnl = t.pnl;
    final exitAt = t.exitAt;
    final exitPrice = t.exitPrice;
    final exit = exitAt == null || exitPrice == null
        ? '보유 중 (기간이 끝날 때까지 팔지 않음)'
        : '${formatDateTime(exitAt.toLocal())} 매도 ${formatKrw(exitPrice)}원, '
            '${t.exitReason == 'stop_loss' ? '손절' : '매도 조건'}';
    return ListTile(
      contentPadding: EdgeInsets.zero,
      title: Text('${formatDateTime(t.entryAt.toLocal())} 매수 ${formatKrw(t.entryPrice)}원'),
      subtitle: Text(exit),
      trailing: pnl == null
          ? null
          : Text(
              '${pnl > 0 ? '+' : ''}${formatKrw(pnl.round())}원',
              style: Theme.of(context).textTheme.titleSmall?.copyWith(color: _signColor(context, pnl)),
            ),
    );
  }
}
