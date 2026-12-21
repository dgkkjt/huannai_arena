from __future__ import annotations

import asyncio
from collections import defaultdict
from copy import deepcopy
import datetime
from heapq import merge
from io import BytesIO
from itertools import groupby

import random
import re
from typing import (
    Any,
    Callable,
    Coroutine,
    Dict,
    FrozenSet,
    Hashable,
    Iterator,
    List,
    Optional,
    Set,
    Tuple,
    TypeVar,
    Union,
)

from loguru import logger

from ..query.mzq.model import MzqBattleResult
from ..query.pcrfans.model import AttackData

from ..database.table import MzqCache, PcrfansCacheData


from ..model import ArenaQueryRecord, FormatSolution


from ..errorclass import (
    AllNoResultError,
    NoFreeCollisionError,
    NotEnoughUnitError,
)

from .tool import (
    get_pic,
    ids_to_str,
    long_id_to_short,
    str_to_ids,
    ids_to_names,
    names_to_ids,
)

from ..constants import CQ_PATTERN, ArenaQueryType, ArenaRecordType
from PIL import Image
from ..pic_recognize import extract_position

from ..database.sqla import arena_sqla, pcr_sqla
from ..query.pcrfans import pcrfans_query
from ..query.mzq import APIError, mzq_query
from hoshino.modules.priconne import chara

query_seq = {
    1: [2, 4, 3],  # 全服查询顺序为[B,日,台]
    2: [1, 3, 4],  # B服查询顺序为[全,台,日]
    3: [1, 2, 4],  # 台服查询顺序为[全,B,日]
    4: [1, 3, 2],  # 日服查询顺序为[全,台,B]
}

_history_simulation_lock = None
_HISTORY_BATCH_SIZE = 8
LineupPair = Tuple[Tuple[int, ...], Tuple[int, ...]]
SuggestionResult = Tuple[List[ArenaQueryRecord], str]
QueryKey = TypeVar("QueryKey", bound=Hashable)
QueryResult = TypeVar("QueryResult")
_pcrfans_refreshes: Dict[Tuple[int, str], asyncio.Task[List[AttackData]]] = {}
_arena_suggestions: Dict[
    Tuple[int, Tuple[str, ...], bool], asyncio.Task[SuggestionResult]
] = {}
_frequent_queries: Dict[int, asyncio.Task[List[str]]] = {}
_mzq_candidate_reads: Dict[
    Tuple[int, Tuple[int, ...], bool],
    asyncio.Task[Tuple[List[MzqCache], List[List[MzqCache]]]],
] = {}
_pcrfans_cache_reads: Dict[
    Tuple[int, str, bool], asyncio.Task[List[PcrfansCacheData]]
] = {}
BattleKey = Tuple[int, str, str]
_pending_battles: Dict[BattleKey, asyncio.Task[List[ArenaQueryRecord]]] = {}
ScoredTeam = Tuple[int, float, FrozenSet[int]]


def _start_inflight_query(
    pending: Dict[QueryKey, asyncio.Task[QueryResult]],
    keys: List[QueryKey],
    query: Coroutine[Any, Any, QueryResult],
) -> asyncio.Task[QueryResult]:
    task = asyncio.create_task(query)
    for key in keys:
        pending[key] = task

    def clear_query(completed: asyncio.Task[QueryResult]) -> None:
        for key in keys:
            if pending.get(key) is completed:
                del pending[key]

    task.add_done_callback(clear_query)
    return task


async def _share_inflight_query(
    pending: Dict[QueryKey, asyncio.Task[QueryResult]],
    key: QueryKey,
    query: Callable[[], Coroutine[Any, Any, QueryResult]],
) -> QueryResult:
    task = pending.get(key)
    if task is None or task.done():
        task = _start_inflight_query(pending, [key], query())
    return await asyncio.shield(task)


async def _frequent_mzq_solutions(limit: int = 50) -> List[str]:
    return await _share_inflight_query(
        _frequent_queries,
        limit,
        lambda: arena_sqla.get_frequent_win_solutions_from_mzq(limit=limit),
    )


async def _refresh_pcrfans_solutions(enemies: List[int], region: int) -> List[AttackData]:
    """合并同区服、同防守阵容正在执行的作业网查询及缓存写入。"""
    async def fetch_and_cache() -> List[AttackData]:
        result = await pcrfans_query(enemies, 1, region, 1)
        if result:
            await arena_sqla.add_pcrfans_record(result, region)
        return result

    return await _share_inflight_query(
        _pcrfans_refreshes, (region, ids_to_str(enemies)), fetch_and_cache
    )


class CollisionFreeTeamGenerator:
    # 三队笛卡尔：每队只枚举「前若干条高分候选 + 末尾占位」，降低组合数且保留补位分支
    COMBO_PER_TEAM_CAP = 30

    def __init__(self, all_query_records: List[List[ArenaQueryRecord]]):
        self.all_query_records = all_query_records
        n_teams = len(all_query_records)
        self._scored_teams: List[List[ScoredTeam]] = []
        for records in all_query_records:
            indices = (
                self.combo_branch_indices(len(records), self.COMBO_PER_TEAM_CAP)
                if n_teams == 3
                else range(len(records))
            )
            candidates = []
            for index in indices:
                record = records[index]
                team = record.solution.atk if record.solution else []
                units = frozenset(team)
                if len(units) == len(team):
                    candidates.append((index, record.score, units))
            self._scored_teams.append(candidates)

    @staticmethod
    def _extend_combinations(
        prefix: Tuple[int, ...],
        score: float,
        used_units: FrozenSet[int],
        last_groups: List[Tuple[float, List[ScoredTeam]]],
    ) -> Iterator[Tuple[Tuple[int, ...], float]]:
        for total, groups in groupby(last_groups, key=lambda group: score + group[0]):
            if total < -250:
                break
            # 浮点数相加后可能同分，按原候选索引保持原来的组合顺序。
            candidates = merge(*(teams for _, teams in groups), key=lambda team: team[0])
            for index, _, units in candidates:
                if used_units.isdisjoint(units):
                    yield (*prefix, index), total

    def _iter_combinations(self) -> Iterator[Tuple[Tuple[int, ...], float]]:
        if len(self._scored_teams) == 2:
            first, last = self._scored_teams
            prefixes = (((i,), score, units) for i, score, units in first)
        elif len(self._scored_teams) == 3:
            first, second, last = self._scored_teams
            prefixes = (
                ((i, j), score1 + score2, units1 | units2)
                for i, score1, units1 in first
                for j, score2, units2 in second
                if units1.isdisjoint(units2)
            )
        else:
            return

        last_groups = [
            (score, list(teams))
            for score, teams in groupby(
                sorted(last, key=lambda team: (-team[1], team[0])),
                key=lambda team: team[1],
            )
        ]
        streams = (
            self._extend_combinations(prefix, score, units, last_groups)
            for prefix, score, units in prefixes
        )
        yield from merge(*streams, key=lambda combo: (-combo[1], combo[0]))

    @staticmethod
    def combo_branch_indices(row_len: int, cap: int) -> List[int]:
        return [i for i in range(min(row_len - 1, cap)) if i != row_len - 1]

    @staticmethod
    async def recommend1team(
        already_used_units: List[int],
    ) -> Optional[ArenaQueryRecord]:
        """推荐1个无冲配队"""
        frequent = await _frequent_mzq_solutions(limit=100)
        for record_6 in frequent:
            record_4 = str_to_ids(record_6)
            team_mix = already_used_units + record_4
            if len(team_mix) == len(set(team_mix)):
                return ArenaQueryRecord(
                    type=ArenaRecordType.pcrfans_often_used,
                    enemies=[],
                    solution=FormatSolution(
                        atk=record_4,
                        up=0,
                        down=0,
                        timestamp=0,
                    ),
                )
        return None

    @staticmethod
    async def recommend2teams(
        already_used_units: List[int],
    ) -> Tuple[Optional[ArenaQueryRecord], Optional[ArenaQueryRecord]]:
        """推荐2个无冲配队"""
        frequent_used_records = (
            await _frequent_mzq_solutions()
            + await arena_sqla.get_frequent_used_solutions_from_pcrfans()
        )

        try_combinations = []
        for record_1_index in range(len(frequent_used_records) - 1):
            try_combinations.extend(
                [record_1_index, record_2_index, record_1_index + record_2_index]
                for record_2_index in range(
                    record_1_index + 1, len(frequent_used_records)
                )
            )
        try_combinations = list(sorted(try_combinations, key=lambda x: x[-1]))

        for try_combination in try_combinations:
            record_6_1_index = try_combination[0]
            record_6_1 = frequent_used_records[record_6_1_index]
            record_4_1 = str_to_ids(record_6_1)

            record_6_2_index = try_combination[1]
            record_6_2 = frequent_used_records[record_6_2_index]
            record_4_2 = str_to_ids(record_6_2)

            team_mix = already_used_units + record_4_1 + record_4_2
            if len(team_mix) == len(set(team_mix)):
                return (
                    ArenaQueryRecord(
                        type=ArenaRecordType.pcrfans_often_used,
                        enemies=[],
                        solution=FormatSolution(
                            atk=record_4_1,
                            up=0,
                            down=0,
                            timestamp=0,
                        ),
                    ),
                    ArenaQueryRecord(
                        type=ArenaRecordType.pcrfans_often_used,
                        enemies=[],
                        solution=FormatSolution(
                            atk=record_4_2,
                            up=0,
                            down=0,
                            timestamp=0,
                        ),
                    ),
                )

        return None, None

    @staticmethod
    async def try_fill_teams(
        records: List[ArenaQueryRecord], team_mix: List[int], val: float
    ) -> bool:
        """尝试填充缺失的队伍。返回 True 表示成功"""
        teams = [record.solution.atk if record.solution else [] for record in records]
        empty_count = sum(not team for team in teams)

        if empty_count == 0:
            return True
        elif empty_count == 1 and val >= -50:
            if rec := await CollisionFreeTeamGenerator.recommend1team(team_mix):
                for i, team in enumerate(teams):
                    if not team:
                        records[i] = rec
                return True
        elif empty_count >= 2 and val >= -150:
            rec1, rec2 = await CollisionFreeTeamGenerator.recommend2teams(team_mix)
            if rec1 and rec2:
                filled = 0
                for i, team in enumerate(teams):
                    if not team and filled < 2:
                        records[i] = rec1 if filled == 0 else rec2
                        filled += 1
                return True
        return False

    async def generate(self, limit: int = 10) -> List[ArenaQueryRecord]:
        """
        生成无冲突的队伍组合

        Args:
            limit: 最多返回多少个组合

        Raises:
            NoFreeCollisionError: 无法找到无冲突的组合
        """
        valid_results = []
        partial_results = []

        for indices, score in self._iter_combinations():
            records = [
                self.all_query_records[i][indices[i]]
                for i in range(len(self.all_query_records))
            ]
            teams = [
                record.solution.atk if record.solution else [] for record in records
            ]
            team_mix = sum(teams, [])

            if len(team_mix) != len(set(team_mix)):
                continue

            if not await self.try_fill_teams(records, team_mix, score):
                if len(self.all_query_records) == 3 and score >= -50:
                    partial_results.extend(
                        records + [ArenaQueryRecord(type=ArenaRecordType.placehodlder)]
                    )
                continue

            valid_results.extend(
                records + [ArenaQueryRecord(type=ArenaRecordType.placehodlder)]
            )
            if len(valid_results) // (len(self.all_query_records) + 1) >= limit:
                break

        if valid_results:
            return valid_results[:-1]
        elif partial_results:
            return partial_results[:-1]
        else:
            raise NoFreeCollisionError()


def remove_duplicates(records: List[ArenaQueryRecord]) -> List[ArenaQueryRecord]:
    seen = set()
    unique_records = []
    for record in records:
        record_tuple = tuple(sorted(record.solution.atk)) if record.solution else ()
        if record_tuple not in seen:
            seen.add(record_tuple)
            unique_records.append(record)
    return unique_records


def wrap_query_results(
    solutions: List[Union[PcrfansCacheData, AttackData, MzqCache, MzqBattleResult]],
    enemies: List[int],
    record_type: ArenaRecordType,
) -> List[ArenaQueryRecord]:
    """将查询结果转换为 ArenaQueryRecord 列表"""
    return [
        ArenaQueryRecord(
            enemies=enemies,
            type=record_type,
            solution=FormatSolution.from_data(solution),
        )
        for solution in solutions
    ]


def build_replace_map(
    enemies_ids: List[int], enemies: List[int], replace_unit: int
) -> Dict[int, int]:
    """构建替换映射"""
    replace_map = {replace_unit: enemy for enemy in enemies_ids if enemy not in enemies}
    return replace_map or {replace_unit: 170201}


class ArenaQuery:
    def __init__(self, region: int, command: str):
        self.region = region
        self.command = command
        self.enemies_ids = []
        self.extra = ""

    @classmethod
    def from_teams(cls, region: int, teams: List[List[int]]) -> "ArenaQuery":
        """用游戏返回的角色 ID 创建查询，无需解析聊天消息。"""
        query = cls(region, "")
        query.enemies_ids = teams
        return query

    async def get_enemies_ids(self) -> Tuple[List[List[int]], str]:
        if self.enemies_ids:
            return self.enemies_ids, self.extra
        if ret := re.match(CQ_PATTERN, self.command):
            image = Image.open(BytesIO(await get_pic(ret[2].replace("&amp;", "&"))))
            self.enemies_ids, self.extra = await extract_position(image)
            if not self.enemies_ids:
                raise NotEnoughUnitError()

            if len(self.enemies_ids) > 3:
                raise ValueError(
                    "请截图pjjc详细对战记录（对战履历详情）（含敌我双方2或3队阵容）"
                )
            return self.enemies_ids, self.extra

        if "#" in self.command and "vs" in self.command:
            cmd = self.command.strip().split("vs")
            atk_part, def_part = cmd[0], cmd[1]
            atk_list = [
                names_to_ids(t.strip()) for t in atk_part.split("#") if t.strip()
            ]
            def_list = [
                names_to_ids(t.strip()) for t in def_part.split("#") if t.strip()
            ]
            if len(atk_list) > 8 or len(def_list) > 8:
                raise ValueError("进攻队或防守队队伍数量超过8")
            self.enemies_ids = [atk_list, def_list]
            atk_names = "\n".join(ids_to_names(atk) for atk in atk_list)
            def_names = "\n".join(ids_to_names(d) for d in def_list)
            self.extra = f"进攻队\n{atk_names}\nVS\n防守队\n{def_names}"
            return self.enemies_ids, self.extra
        elif "vs" in self.command:
            args = self.command.strip().split("vs")
            atk = names_to_ids(args[0])
            enemies = names_to_ids(args[1])
            self.enemies_ids = [
                atk,
                enemies,
            ]
            self.extra = f"【{ids_to_names(atk)}】VS【{ids_to_names(enemies)}】"
            return self.enemies_ids, self.extra

        elif "#" in self.command:
            args = self.command.strip().split("#")
            self.enemies_ids = [names_to_ids(arg) for arg in args if arg.strip()]
            if len(self.enemies_ids) > 3:
                raise ValueError("队伍数量超过3")
            self.extra = (
                "多队查询，敌方队伍分别为：【"
                + "】、【".join(ids_to_names(ids) for ids in self.enemies_ids)
                + "】"
            )
            return self.enemies_ids, self.extra
        ids = names_to_ids(self.command)
        self.enemies_ids = [
            ids,
        ]
        self.extra = f"防守方【{'，'.join([chara.fromid(long_id_to_short(unit_id)).name for unit_id in ids])}】"
        return self.enemies_ids, self.extra

    async def run_single_simulation(self) -> Tuple[ArenaQueryRecord, str]:
        """简化版同步战斗模拟"""
        (atk, enemies), msg = await self.get_enemies_ids()

        result = await self.run_sumulate_battle(user_teams=[atk], enemy_teams=[enemies])
        return result[0], msg

    async def matrix_simulate(
        self,
    ) -> Tuple[
        List[List[int]],
        List[List[int]],
        List[List[Optional[ArenaQueryRecord]]],
        str,
    ]:
        (atk_list, def_list), extra = await self.get_enemies_ids()
        user_teams: List[List[int]] = []
        enemy_teams: List[List[int]] = []
        for atk in atk_list:
            for defn in def_list:
                user_teams.append(atk)
                enemy_teams.append(defn)

        records = await self.run_sumulate_battle(
            user_teams=user_teams, enemy_teams=enemy_teams
        )
        result_map: Dict[Tuple[str, str], ArenaQueryRecord] = {
            (ids_to_str(r.solution.atk), ids_to_str(r.enemies)): r
            for r in records
            if r.solution
        }
        matrix: List[List[Optional[ArenaQueryRecord]]] = [
            [result_map.get((ids_to_str(atk), ids_to_str(defn))) for defn in def_list]
            for atk in atk_list
        ]

        return atk_list, def_list, matrix, extra

    async def run_sumulate_battle(
        self,
        user_teams: List[List[int]],
        enemy_teams: List[List[int]],
        *,
        share_inflight: bool = False,
    ) -> List[ArenaQueryRecord]:
        """简化版多组同步战斗模拟，批量提交到服务器"""
        if not user_teams or not enemy_teams:
            return []

        await pcr_sqla.get_all_units(
            unit for team in user_teams + enemy_teams for unit in team
        )
        user_teams = [pcr_sqla.deck_sort_unit(t, strict=True) for t in user_teams]
        enemy_teams = [pcr_sqla.deck_sort_unit(t, strict=True) for t in enemy_teams]
        if share_inflight:
            records = await self._run_shared_battles(user_teams, enemy_teams)
        else:
            records = await self._simulate_and_cache(user_teams, enemy_teams)
        if not records:
            raise ValueError("模拟对战提交失败，请稍后再试")
        return records

    async def _simulate_and_cache(
        self, user_teams: List[List[int]], enemy_teams: List[List[int]]
    ) -> List[ArenaQueryRecord]:
        result = await mzq_query.run_simulate_battle(
            user_ids=user_teams,
            enemy_ids=enemy_teams,
        )
        if not result:
            return []
        await arena_sqla.add_mzq_records(result, self.region)
        return [
            ArenaQueryRecord(
                type=ArenaRecordType.mzq,
                enemies=res.enemies,
                solution=FormatSolution.from_data(res),
            )
            for res in result
        ]

    async def _run_shared_battles(
        self, user_teams: List[List[int]], enemy_teams: List[List[int]]
    ) -> List[ArenaQueryRecord]:
        """同区服相同攻防队伍只共享正在执行的模拟，其他队伍立即批量提交。"""
        keys: List[BattleKey] = []
        missing: Dict[BattleKey, Tuple[List[int], List[int]]] = {}
        tasks: Set[asyncio.Task[List[ArenaQueryRecord]]] = set()
        for attackers, enemies in zip(user_teams, enemy_teams):
            key = (self.region, ids_to_str(attackers), ids_to_str(enemies))
            keys.append(key)
            task = _pending_battles.get(key)
            if task is not None and not task.done():
                tasks.add(task)
            else:
                missing.setdefault(key, (attackers, enemies))

        if missing:
            tasks.add(
                _start_inflight_query(
                    _pending_battles,
                    list(missing),
                    self._simulate_and_cache(
                        [attackers for attackers, _ in missing.values()],
                        [enemies for _, enemies in missing.values()],
                    ),
                )
            )

        batches = await asyncio.gather(*(asyncio.shield(task) for task in tasks))
        records = {
            (self.region, ids_to_str(record.solution.atk), ids_to_str(record.enemies)): record
            for batch in batches
            for record in batch
        }
        return [deepcopy(records[key]) for key in keys if key in records]

    async def mzq_check(
        self, use_cache: bool = True, *, allow_partial: bool = False
    ) -> SuggestionResult:
        enemies_teams, extra = await self.get_enemies_ids()

        simulation_teams = []
        for enemy_team in enemies_teams:
            if len(enemy_team) < 5:
                if allow_partial and len(enemy_team) == 4:
                    continue
                return [], f"{extra}请提供完整的5人编队进行模拟对战提交"
            simulation_teams.append(enemy_team)

        await pcr_sqla.get_all_units(unit for team in simulation_teams for unit in team)
        if any(not pcr_sqla.check_units_exist(team) for team in simulation_teams):
            return [], f"{extra}敌方队伍包含数据库不存在的单位"

        if not use_cache:
            results, note = await self._simulate_suggestions(
                enemies_teams, simulation_teams, use_cache=False
            )
            return results, note or extra

        key = (self.region, tuple(ids_to_str(team) for team in enemies_teams), allow_partial)
        results, note = await _share_inflight_query(
            _arena_suggestions,
            key,
            lambda: self._simulate_suggestions(enemies_teams, simulation_teams, use_cache=True),
        )
        return deepcopy(results), note or extra

    async def _simulate_suggestions(
        self,
        enemies_teams: List[List[int]],
        simulation_teams: List[List[int]],
        *,
        use_cache: bool,
    ) -> SuggestionResult:
        t0 = datetime.datetime.now().timestamp()
        query_dict: Dict[str, List[ArenaQueryRecord]] = {}
        team_results = await asyncio.gather(
            *(
                self.single_arena_query(query_team=team, for_simulation=True)
                for team in simulation_teams
            )
        )
        for enemy_team, results in zip(simulation_teams, team_results):
            query_dict[ids_to_str(enemy_team)] = sorted(
                [r for r in results if r.solution],
                key=lambda x: x.score,
                reverse=True,
            )

        teams_to_simulate: Dict[str, List[ArenaQueryRecord]] = {
            key: [] for key in query_dict
        }

        win_count: Dict[str, int] = {key: 0 for key in query_dict}
        existing_atk: Dict[str, Set[str]] = defaultdict(set)
        if use_cache:
            pair_keys = [
                (ids_to_str(result.solution.atk), key)
                for key, results in query_dict.items()
                for result in results
            ]
            cache_map: Dict[Tuple[str, str], MzqCache] = (
                await arena_sqla.get_mzq_caches_by_pair_keys(pair_keys, self.region)
            )

            for key, results in query_dict.items():
                for result in results:
                    atk_s = ids_to_str(result.solution.atk)
                    if record := cache_map.get((atk_s, key)):
                        existing_atk[key].add(atk_s)
                        if record.win_rate >= 0.8:
                            win_count[key] += 1
                    else:
                        teams_to_simulate[key].append(result)
        else:
            for key, results in query_dict.items():
                teams_to_simulate[key].extend(results)

        await pcr_sqla.get_all_units(
            unit
            for results in teams_to_simulate.values()
            for result in results
            for unit in result.solution.atk
        )
        atk_teams: List[List[int]] = []
        enemy_teams: List[List[int]] = []
        for key, lst in teams_to_simulate.items():
            lst = [r for r in lst if pcr_sqla.check_units_exist(r.solution.atk)]
            if not lst:
                continue
            if use_cache:
                lst = random.sample(lst, min(len(lst), 38))
            def_ids = str_to_ids(key)
            for result in lst:
                existing_atk[key].add(ids_to_str(result.solution.atk))
                atk_teams.append(result.solution.atk)
                enemy_teams.append(def_ids)
        logger.info(
            f"需要模拟的队伍数：{len(atk_teams)}, 解生成时间：{datetime.datetime.now().timestamp() - t0:.2f}s"
        )
        t0 = datetime.datetime.now().timestamp()
        sim_records = await self.run_sumulate_battle(
            user_teams=atk_teams,
            enemy_teams=enemy_teams,
            share_inflight=use_cache,
        )
        logger.info(
            f"模拟对战完成，时间：{datetime.datetime.now().timestamp() - t0:.2f}s"
        )
        qkeys = frozenset(query_dict)
        for r in sim_records:
            sol = r.solution
            if sol and sol.win_rate >= 0.8:
                en = ids_to_str(r.enemies)
                if en in qkeys:
                    win_count[en] += 1
        if supplement_needed := {k: v for k, v in win_count.items() if v < 10}:
            logger.info(
                f"敌方队伍胜利结果不足，补充模拟：{len(supplement_needed)}个队伍"
            )
            t0 = datetime.datetime.now().timestamp()
            frequent_teams = await _frequent_mzq_solutions(limit=100)
            frequent_attackers = [(key, str_to_ids(key)) for key in frequent_teams]
            await pcr_sqla.get_all_units(
                unit for _, team in frequent_attackers for unit in team
            )
            frequent_attackers = [
                (key, team)
                for key, team in frequent_attackers
                if pcr_sqla.check_units_exist(team)
            ]
            if use_cache:
                sup_pairs: List[Tuple[str, str]] = []
                for key in supplement_needed:
                    sup_pairs.extend(
                        (atk_str, key)
                        for atk_str, _ in frequent_attackers
                        if atk_str not in existing_atk[key]
                    )
                sup_cache_map = await arena_sqla.get_mzq_caches_by_pair_keys(
                    sup_pairs, self.region
                )
            else:
                sup_cache_map = {}

            atk_teams.clear()
            enemy_teams.clear()

            for key in supplement_needed:
                num = 0
                cap = 38 - win_count[key]
                def_ids = str_to_ids(key)
                for atk_str, atk_ids in frequent_attackers:
                    if num >= cap:
                        break
                    if atk_str in existing_atk[key]:
                        continue
                    if (atk_str, key) in sup_cache_map:
                        continue
                    num += 1
                    atk_teams.append(atk_ids)
                    enemy_teams.append(def_ids)
                    existing_atk[key].add(atk_str)

            logger.info(
                f"补充模拟队伍数：{len(atk_teams)}, 时间：{datetime.datetime.now().timestamp() - t0:.2f}s"
            )
            t0 = datetime.datetime.now().timestamp()
            await self.run_sumulate_battle(
                user_teams=atk_teams,
                enemy_teams=enemy_teams,
                share_inflight=use_cache,
            )
            logger.info(
                f"补充模拟对战完成，时间：{datetime.datetime.now().timestamp() - t0:.2f}s"
            )
        return await self._query_arena_teams(
            enemies_teams,
            allow=(ArenaQueryType.mzq,),
            limit=10,
        )

    async def single_arena_query(
        self,
        query_team: List[int],
        allow: Tuple[ArenaQueryType] = None,
        *,
        for_simulation: bool = False,
    ) -> List[ArenaQueryRecord]:
        if allow is None:
            allow = (ArenaQueryType.mzq, ArenaQueryType.pcrfans)
        records = []
        if len(set(query_team)) != 1 or query_team[0] != 100001:
            has_mzq = ArenaQueryType.mzq in allow
            has_pcr = ArenaQueryType.pcrfans in allow
            if has_mzq and has_pcr:
                mzq_part, pcr_part = await asyncio.gather(
                    self.single_mzq_cache_query(query_team, for_simulation=for_simulation),
                    self.single_pcrfans_arena_query(query_team),
                )
                records += mzq_part + pcr_part
            else:
                for atype in allow:
                    if atype == ArenaQueryType.mzq:
                        records += await self.single_mzq_cache_query(
                            query_team, for_simulation=for_simulation
                        )
                    elif atype == ArenaQueryType.pcrfans:
                        records += await self.single_pcrfans_arena_query(query_team)
            records = remove_duplicates(records)
        return records

    async def arena_query(
        self, allow: Tuple[ArenaQueryType] = None, limit: int = 10
    ) -> SuggestionResult:
        if allow is None:
            allow = (ArenaQueryType.mzq, ArenaQueryType.pcrfans)

        enemies_teams, extra = await self.get_enemies_ids()
        results, note = await self._query_arena_teams(enemies_teams, allow, limit)
        return results, note or extra

    async def _query_arena_teams(
        self, enemies_teams: List[List[int]], allow: Tuple[ArenaQueryType], limit: int
    ) -> SuggestionResult:
        all_query_records = []
        team_has_result = 0

        record_lists = await asyncio.gather(
            *(
                self.single_arena_query(query_team, allow)
                for query_team in enemies_teams
            )
        )
        for records in record_lists:
            if records:
                team_has_result += 1
                records = sorted(records, key=lambda x: x.score, reverse=True)
            all_query_records.append(
                records + [ArenaQueryRecord(type=ArenaRecordType.placehodlder)]
            )

        # 处理查询结果
        if team_has_result == 0 and len(enemies_teams) == 3:
            raise AllNoResultError()

        if len(enemies_teams) == 1:
            records = all_query_records[0]
            return (records[:limit] if len(records) > 1 else []), ""

        if team_has_result == 1:
            for index, records in enumerate(all_query_records, start=1):
                if len(records) > 1:
                    return records[:limit], f"仅第{index}队查询到解法！"

        # 处理多队情况，生成无冲突组合
        collision_free_generator = CollisionFreeTeamGenerator(all_query_records)
        return (
            await collision_free_generator.generate(limit=limit),
            "",
        )

    async def find_mzq_approximate_team(
        self, _enemies: List[int], replae_unit: int = 100001
    ) -> List[ArenaQueryRecord]:
        enemies = [e for e in _enemies if e != replae_unit]
        full_enemies_list = await arena_sqla.get_mzq_approximate_team(enemies)
        return self._format_mzq_approximate_teams(full_enemies_list, enemies, replae_unit)

    @staticmethod
    def _format_mzq_approximate_teams(
        matches: List[MzqCache], enemies: List[int], replaced_unit: int
    ) -> List[ArenaQueryRecord]:
        result_list = []
        for full_enemies in matches:
            enemies_ids = str_to_ids(full_enemies.enemies)
            if replaced_unit not in enemies_ids:
                result_list.append(
                    ArenaQueryRecord(
                        enemies=enemies_ids,
                        type=ArenaRecordType.mzq_approximate,
                        solution=FormatSolution.from_data(full_enemies),
                        replace=build_replace_map(enemies_ids, enemies, replaced_unit),
                    )
                )
        return result_list

    async def find_pcrfans_approximate_team(
        self, _enemies: List[int], replae_unit: int = 100001
    ) -> List[ArenaQueryRecord]:
        enemies = [e for e in _enemies if e != replae_unit]
        logger.info(f"查询近似解：{sorted(enemies)}")

        full_enemies_list = await arena_sqla.get_pcrfans_approximate_team(
            enemies, self.region
        )

        matching_enemies = []
        for full_enemies in full_enemies_list:
            enemies_ids = str_to_ids(full_enemies.enemies)
            if replae_unit not in enemies_ids:
                matching_enemies.append((full_enemies.id, enemies_ids))

        cached_solutions = await arena_sqla.get_pcrfans_cache_data_by_ids(
            [cache_id for cache_id, _ in matching_enemies]
        )
        result_list = []
        for cache_id, enemies_ids in matching_enemies:
            for solution in cached_solutions.get(cache_id, ()):
                result_list.append(
                    ArenaQueryRecord(
                        enemies=enemies_ids,
                        type=ArenaRecordType.pcrfans_approximate,
                        solution=FormatSolution.from_data(solution),
                        replace=build_replace_map(enemies_ids, enemies, replae_unit),
                    )
                )

        if len(result_list) < 10:
            logger.info("结果较少，查询pcrfans近似解补充")
            resp = await _refresh_pcrfans_solutions(enemies, self.region)
            result_list.extend(
                ArenaQueryRecord(
                    enemies=record.def_,
                    type=ArenaRecordType.pcrfans_approximate,
                    solution=FormatSolution.from_data(record),
                    replace=build_replace_map(record.def_, enemies, replae_unit),
                )
                for record in resp
            )
        return result_list

    async def single_mzq_cache_query(
        self, enemies: List[int], *, for_simulation: bool = False
    ) -> List[ArenaQueryRecord]:
        if len(enemies) <= 4:
            return await self.find_mzq_approximate_team(enemies)

        lineups = [
            [unit for unit in enemies if unit != replaced] for replaced in enemies
        ]
        region = 3 if self.region == 3 else 2
        exact, approximate = await _share_inflight_query(
            _mzq_candidate_reads,
            (region, tuple(enemies), for_simulation),
            lambda: arena_sqla.get_mzq_exact_and_approximate(
                ids_to_str(enemies), lineups, region, include_expired=for_simulation
            ),
        )
        mzq_result = wrap_query_results(exact, enemies, ArenaRecordType.mzq)
        for matches, lineup, replaced in zip(approximate, lineups, enemies):
            mzq_result.extend(
                self._format_mzq_approximate_teams(matches, lineup, replaced)
            )
        return mzq_result

    async def single_pcrfans_arena_query(
        self, enemies: List[int]
    ) -> List[ArenaQueryRecord]:
        if len(enemies) <= 4:
            return await self.find_pcrfans_approximate_team(enemies)

        enemies_str = ids_to_str(enemies)

        # 尝试查询缓存（5天内）
        result = await _share_inflight_query(
            _pcrfans_cache_reads,
            (self.region, enemies_str, True),
            lambda: arena_sqla.get_pcrfans_cache_data_by_enemies(
                enemies_str, self.region, 5
            ),
        )
        if result:
            return wrap_query_results(result, enemies, ArenaRecordType.pcrfans_cache)

        # 尝试新查询
        result = await _refresh_pcrfans_solutions(enemies, self.region)
        if result:
            return wrap_query_results(result, enemies, ArenaRecordType.pcrfans)

        result = await _share_inflight_query(
            _pcrfans_cache_reads,
            (self.region, enemies_str, False),
            lambda: arena_sqla.get_pcrfans_cache_data_by_regions(
                enemies_str, [self.region, *query_seq.get(self.region, ())]
            ),
        )
        if result:
            return wrap_query_results(result, enemies, ArenaRecordType.pcrfans_cache)

        # 返回近似解
        result = []
        for enemy_unit in enemies:
            result += await self.find_pcrfans_approximate_team(
                enemies, replae_unit=enemy_unit
            )
        return random.sample(result, min(len(result), 50))


async def simulate_history_lineups(
    region: int, lineups: List[LineupPair]
) -> Set[LineupPair]:
    """Run uncached history matchups with the recommendation simulator's settings."""
    valid_lineups = [
        (attackers, defenders)
        for attackers, defenders in lineups
        if len(attackers) == len(set(attackers)) == 5
        and len(defenders) == len(set(defenders)) == 5
    ]
    await pcr_sqla.get_all_units(
        unit for attackers, defenders in valid_lineups for unit in attackers + defenders
    )
    pairs = {
        (ids_to_str(attackers), ids_to_str(defenders)): (attackers, defenders)
        for attackers, defenders in valid_lineups
        if pcr_sqla.check_units_exist(attackers)
        and pcr_sqla.check_units_exist(defenders)
    }
    if not pairs:
        return set()

    global _history_simulation_lock
    if _history_simulation_lock is None:
        _history_simulation_lock = asyncio.Lock()
    async with _history_simulation_lock:
        cache = await arena_sqla.get_mzq_caches_by_pair_keys(list(pairs), region)
        completed = set(cache)
        pending = [key for key in pairs if key not in completed]
        query = ArenaQuery(region, "")
        for start in range(0, len(pending), _HISTORY_BATCH_SIZE):
            batch = [pairs[key] for key in pending[start : start + _HISTORY_BATCH_SIZE]]
            try:
                results = await query.run_sumulate_battle(
                    user_teams=[list(attackers) for attackers, _ in batch],
                    enemy_teams=[list(defenders) for _, defenders in batch],
                    share_inflight=True,
                )
            except (APIError, ValueError) as error:
                logger.warning(f"竞技场战报模拟暂缓：{error}")
                break
            completed.update(
                (ids_to_str(row.solution.atk), ids_to_str(row.enemies))
                for row in results
            )
        return {pairs[key] for key in completed}
