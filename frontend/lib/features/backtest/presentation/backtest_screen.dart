import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../strategy/domain/strategy.dart';
import '../data/backtest_repository.dart';
import '../domain/backtest.dart';
import 'backtest_result_screen.dart';

/// 넓은 화면에서 입력칸과 목록이 끝없이 늘어나지 않게 한다.
const backtestMaxWidth = 900.0;

/// 전략 하나의 백테스트를 설정해 실행하고, 지난 결과를 다시 연다.
class BacktestScreen extends ConsumerStatefulWidget {
  const BacktestScreen({super.key, required this.strategy});

  final Strategy strategy;

  @override
  ConsumerState<BacktestScreen> createState() => _BacktestScreenState();
}

class _BacktestScreenState extends ConsumerState<BacktestScreen> {
  final _formKey = GlobalKey<FormState>();
  final _cash = TextEditingController(text: '10,000,000');
  final _fee = TextEditingController(text: '0.05');
  BacktestInterval _interval = BacktestInterval.hour;
  late DateTimeRange _range = _interval.defaultRange(DateTime.now().toUtc());
  bool _submitting = false;
  String? _error;

  @override
  void dispose() {
    _cash.dispose();
    _fee.dispose();
    super.dispose();
  }

  double? _num(TextEditingController c) => double.tryParse(c.text.replaceAll(',', '').trim());

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final periodOk = _interval.allows(_range);
    return Scaffold(
      appBar: AppBar(title: const Text('백테스트')),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: backtestMaxWidth),
          child: Form(
            key: _formKey,
            child: ListView(
              padding: const EdgeInsets.all(16),
              children: [
                Text(widget.strategy.name, style: theme.textTheme.titleLarge),
                const SizedBox(height: 4),
                Text('${widget.strategy.symbol}\n${widget.strategy.summary}'),
                const SizedBox(height: 24),
                Text('봉 간격', style: theme.textTheme.titleSmall),
                const SizedBox(height: 8),
                SegmentedButton<BacktestInterval>(
                  segments: [
                    for (final i in BacktestInterval.values) ButtonSegment(value: i, label: Text(i.label)),
                  ],
                  selected: {_interval},
                  onSelectionChanged: (s) => setState(() {
                    _interval = s.first;
                    _range = _interval.defaultRange(DateTime.now().toUtc());
                  }),
                ),
                const SizedBox(height: 16),
                InkWell(
                  key: const ValueKey('field-period'),
                  onTap: _pickRange,
                  child: InputDecorator(
                    decoration: InputDecoration(
                      labelText: '기간',
                      helperText: '최대 ${_interval.maxDays}일. 하루는 한국 시간 오전 9시에 시작해요.',
                      errorText: periodOk ? null : '${_interval.label} 봉은 최대 ${_interval.maxDays}일까지 할 수 있어요.',
                      border: const OutlineInputBorder(),
                      suffixIcon: const Icon(Icons.date_range),
                    ),
                    child: Text('${formatDate(_range.start)} ~ ${formatDate(_range.end)}'),
                  ),
                ),
                const SizedBox(height: 16),
                _numberField(
                  key: 'field-initial-cash',
                  controller: _cash,
                  label: '투자금',
                  suffix: '원',
                  helper: '이 금액보다 비싼 매수는 거부된 주문으로 세요.',
                  validator: (v) {
                    if (v == null || v <= 0) return '0보다 큰 금액을 입력하세요.';
                    return v > 1e12 ? '1조 원 이하로 입력하세요.' : null; // 서버 상한과 같은 값
                  },
                ),
                const SizedBox(height: 16),
                _numberField(
                  key: 'field-fee',
                  controller: _fee,
                  label: '수수료',
                  suffix: '%',
                  helper: '매수와 매도에 각각 적용해요.',
                  validator: (v) => v == null || v < 0 || v > 5 ? '0에서 5 사이로 입력하세요.' : null,
                ),
                if (_error != null) ...[
                  const SizedBox(height: 16),
                  Text(_error!, style: TextStyle(color: theme.colorScheme.error)),
                ],
                const SizedBox(height: 16),
                FilledButton.icon(
                  key: const ValueKey('backtest-run'),
                  onPressed: _submitting || !periodOk ? null : _submit,
                  icon: const Icon(Icons.play_arrow),
                  label: Text(_submitting ? '요청하는 중' : '백테스트 실행'),
                ),
                const SizedBox(height: 32),
                Text('지난 결과', style: theme.textTheme.titleMedium),
                _PastRuns(strategyId: widget.strategy.id, onOpen: _open),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _numberField({
    required String key,
    required TextEditingController controller,
    required String label,
    required String suffix,
    required String helper,
    required String? Function(double? value) validator,
  }) {
    return TextFormField(
      key: ValueKey(key),
      controller: controller,
      decoration: InputDecoration(
        labelText: label,
        suffixText: suffix,
        helperText: helper,
        border: const OutlineInputBorder(),
      ),
      keyboardType: const TextInputType.numberWithOptions(decimal: true),
      inputFormatters: [FilteringTextInputFormatter.allow(RegExp(r'[0-9.,]'))],
      validator: (_) => validator(_num(controller)),
    );
  }

  Future<void> _pickRange() async {
    final now = DateTime.now().toUtc();
    final picked = await showDateRangePicker(
      context: context,
      initialDateRange: _range,
      firstDate: DateTime(2017, 9, 25), // 업비트가 거래를 시작한 무렵
      lastDate: DateTime(now.year, now.month, now.day),
      helpText: '백테스트 기간',
      saveText: '확인',
      cancelText: '취소',
      confirmText: '확인',
      fieldStartLabelText: '시작일',
      fieldEndLabelText: '종료일',
    );
    if (picked != null && mounted) setState(() => _range = picked);
  }

  Future<void> _submit() async {
    if (!(_formKey.currentState?.validate() ?? false)) return;
    setState(() {
      _submitting = true;
      _error = null;
    });
    try {
      final run = await ref.read(backtestRepositoryProvider).request(
            BacktestRequest(
              strategyId: widget.strategy.id,
              interval: _interval,
              range: _range,
              initialCash: _num(_cash)!,
              feeRate: _num(_fee)! / 100,
            ),
          );
      if (mounted) _open(run.id);
    } on DioException catch (e) {
      // 입력 형식 오류(422)는 detail이 문장이 아니라 목록이다.
      final detail = e.response?.data is Map ? (e.response!.data as Map)['detail'] : null;
      if (mounted) setState(() => _error = detail is String ? detail : '백테스트를 요청하지 못했어요. 잠시 후 다시 시도해 주세요.');
    } finally {
      if (mounted) setState(() => _submitting = false);
    }
  }

  Future<void> _open(int runId) async {
    await Navigator.of(context).push(
      MaterialPageRoute<void>(builder: (_) => BacktestResultScreen(runId: runId)),
    );
    if (mounted) ref.invalidate(backtestListProvider(widget.strategy.id));
  }
}

class _PastRuns extends ConsumerWidget {
  const _PastRuns({required this.strategyId, required this.onOpen});

  final int strategyId;
  final void Function(int runId) onOpen;

  static String _result(BacktestRun run) => switch (run.status) {
        BacktestStatus.queued => '대기 중',
        BacktestStatus.running => '실행 중',
        BacktestStatus.failed => '실패',
        BacktestStatus.completed => formatPercent(run.summary!.totalReturn),
      };

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    return ref.watch(backtestListProvider(strategyId)).when(
          data: (runs) => runs.isEmpty
              ? const Padding(padding: EdgeInsets.symmetric(vertical: 16), child: Text('아직 실행한 백테스트가 없어요.'))
              : Column(
                  children: [
                    for (final run in runs)
                      ListTile(
                        key: ValueKey('backtest-${run.id}'),
                        contentPadding: EdgeInsets.zero,
                        title: Text(run.period),
                        subtitle: Text('${run.interval.label} 봉, ${formatDateTime(run.createdAt.toLocal())} 실행'),
                        trailing: Text(_result(run), style: Theme.of(context).textTheme.titleSmall),
                        onTap: () => onOpen(run.id),
                      ),
                  ],
                ),
          loading: () => const Padding(
            padding: EdgeInsets.all(16),
            child: Center(child: CircularProgressIndicator()),
          ),
          error: (_, _) => const Padding(
            padding: EdgeInsets.symmetric(vertical: 16),
            child: Text('지난 결과를 불러오지 못했어요.'),
          ),
        );
  }
}
