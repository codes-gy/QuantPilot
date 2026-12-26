import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../core/di/providers.dart';
import '../../../core/network/api_client.dart';
import '../domain/backtest.dart';

class BacktestRepository {
  BacktestRepository(this._api);

  final ApiClient _api;

  /// 백테스트를 요청한다. 진행 중인 것이 있으면 409, 설정이 잘못됐으면 422와 이유(detail)를 돌려준다.
  Future<BacktestRun> request(BacktestRequest request) async {
    final response = await _api.dio.post('/backtests', data: request.toJson());
    return BacktestRun.fromJson(response.data as Map<String, dynamic>);
  }

  Future<BacktestRun> fetch(int id) async {
    final response = await _api.dio.get('/backtests/$id');
    return BacktestRun.fromJson(response.data as Map<String, dynamic>);
  }

  /// 이 전략의 지난 백테스트 (최신순, 거래 목록 없음)
  Future<List<BacktestRun>> fetchAll(int strategyId) async {
    final response = await _api.dio.get('/backtests', queryParameters: {'strategy_id': strategyId});
    return (response.data as List).map((e) => BacktestRun.fromJson(e as Map<String, dynamic>)).toList();
  }
}

final backtestRepositoryProvider = Provider(
  (ref) => BacktestRepository(ref.watch(apiClientProvider)),
);

final backtestListProvider = FutureProvider.autoDispose.family<List<BacktestRun>, int>(
  (ref, strategyId) => ref.watch(backtestRepositoryProvider).fetchAll(strategyId),
);

const backtestPollInterval = Duration(seconds: 2);

/// 끝날 때까지 주기적으로 다시 조회한다. 화면을 닫으면 멈춘다.
final backtestRunProvider = StreamProvider.autoDispose.family<BacktestRun, int>((ref, id) async* {
  final repo = ref.watch(backtestRepositoryProvider);
  while (true) {
    final run = await repo.fetch(id);
    yield run;
    if (run.isFinished) return;
    await Future<void>.delayed(backtestPollInterval);
  }
});
