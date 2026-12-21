import asyncio
import os
import time
from functools import wraps
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    TypeVar,
    overload,
)
from typing_extensions import Concatenate, ParamSpec

from sqlalchemy import and_, case, delete, func, insert, literal, or_, tuple_, union_all
from sqlalchemy.future import select
from sqlalchemy.orm import aliased

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlmodel import distinct

from ..query.mzq.model import MzqBattleResult

from ..utils.tool import ids_to_str

from ..query.pcrfans.model import AttackData
from .table import (
    ArenaModel,
    MzqCache,
    MzqDetail,
    PcrfansCache,
    UnitData,
    PcrfansDetail,
    PcrfansCacheData,
    UnitTalent,
)
from ..setting import db_config, mzq_config

T = TypeVar("T")
P = ParamSpec("P")


def _mzq_cache_cutoff() -> int:
    return int(time.time()) - mzq_config.cache_ttl_hours * 3600


def _mzq_pair_filter(pairs: List[Tuple[str, str]]):
    attackers_by_enemies: Dict[str, List[str]] = {}
    for attackers, enemies in pairs:
        attackers_by_enemies.setdefault(enemies, []).append(attackers)
    # 竞技场建议通常只有一至三支防守队；大量不同防守队会产生过多 OR 分支。
    if len(attackers_by_enemies) > 3:
        return tuple_(MzqCache.attackers, MzqCache.enemies).in_(pairs)
    return or_(
        *(
            and_(MzqCache.enemies == enemies, MzqCache.attackers.in_(attackers))
            for enemies, attackers in attackers_by_enemies.items()
        )
    )


def _keep_latest_mzq_rows(
    cache: Dict[Tuple[str, str], MzqCache], rows: Iterable[MzqCache]
) -> None:
    # 旧库存在重复攻防记录时，查询计划的变化不应改变使用的缓存版本。
    for row in rows:
        key = (row.attackers, row.enemies)
        previous = cache.get(key)
        if previous is None or (row.timestamp, row.id) > (previous.timestamp, previous.id):
            cache[key] = row


@overload
def session(
    func: Callable[Concatenate[Any, "AsyncSession", P], Awaitable[T]],
) -> Callable[Concatenate[Any, P], Awaitable[T]]: ...


def session(
    func: Callable[Concatenate[Any, AsyncSession, P], Awaitable[T]],
) -> Callable[Concatenate[Any, P], Awaitable[T]]:
    @wraps(func)
    async def wrapper(self, *args, **kwargs):
        async with self.async_session() as _session:
            async with _session.begin():
                return await func(self, _session, *args, **kwargs)

    return wrapper  # 返回包装后的函数


class PCRDatabase:
    def __init__(self, url: str):
        # 增加连接池限制，减少资源占用
        self.engine = create_async_engine(
            url,
            pool_recycle=1500,
            # pool_size=5,  # 最大连接数
            # max_overflow=2,  # 允许的最大溢出连接数
        )
        self.async_session = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession
        )
        self.units: Dict[int, UnitData] = {}
        self._units_hour: Optional[int] = None
        self._units_refreshes = 0
        self._access_lock = None
        self._update_lock = None

    @property
    def access_lock(self):
        # Python 3.8 的 Lock 绑定创建时的事件循环，需要在异步调用内创建。
        if self._access_lock is None:
            self._access_lock = asyncio.Lock()
        return self._access_lock

    @property
    def update_lock(self):
        if self._update_lock is None:
            self._update_lock = asyncio.Lock()
        return self._update_lock

    async def replace_database(self, downloaded: Path, units: dict):
        async with self.access_lock:
            await self.engine.dispose()
            os.replace(str(downloaded), self.engine.url.database)
            self.units = units
            self._units_hour = int(time.time()) // 3600
            self._units_refreshes = 1

    def check_units_exist(self, unit_ids: List[int]) -> bool:
        """检查单位ID是否都存在于数据库中"""
        return all(unit_id in self.units for unit_id in unit_ids)

    async def get_all_units(
        self, required_ids: Iterable[int] = ()
    ) -> Dict[int, UnitData]:
        """每个整点小时刷新一次，缺少需要的角色时再刷新一次。"""
        async with self.access_lock:
            hour = int(time.time()) // 3600
            if hour != self._units_hour:
                self._units_hour = hour
                self._units_refreshes = 0
            if self._units_refreshes >= 2 or (
                self._units_refreshes == 1
                and all(unit == 100001 or unit in self.units for unit in required_ids)
            ):
                return self.units

            async with self.async_session.begin() as session:
                result = await session.execute(
                    select(
                        UnitData.unit_id,
                        UnitData.search_area_width,
                        UnitTalent.talent_id,
                    ).where(UnitData.unit_id == UnitTalent.unit_id)
                )
                units = result.fetchall()
            self.units = {
                unit.unit_id: (unit.search_area_width, unit.talent_id) for unit in units
            }
            self._units_refreshes += 1
        return self.units

    def deck_sort_unit(self, units: List[int], strict: bool = False) -> List[int]:
        not_found = [unit_id for unit_id in units if unit_id not in self.units]
        if strict and not_found:  # 严格模式
            raise ValueError(f"一些单位ID在数据库中未找到: {not_found}")

        if strict:
            # strict 模式下已确保所有单位存在，直接排序
            return sorted(
                units,
                key=lambda x: self.units[x][0],
            )
        else:
            return sorted(
                units,
                key=lambda x: self.units.get(x, (9999, None))[0],
            )

    def get_unit_talent(self, unit_id: int) -> int:
        """获取单位的天赋ID，未找到返回0"""
        return self.units.get(unit_id, (None, 0))[1]


class ArenaDatabase:
    def __init__(self, url: str):
        is_pg = url.startswith("postgresql")
        pool_kwargs = (
            {
                "pool_size": db_config.arena_pool_size,
                "max_overflow": db_config.arena_max_overflow,
                "pool_timeout": db_config.arena_pool_timeout,
            }
            if is_pg
            else {}
        )
        self.engine = create_async_engine(
            url,
            pool_recycle=1500,
            **pool_kwargs,
        )
        self.async_session = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession
        )

    async def create_all(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(ArenaModel.metadata.create_all)

    @session
    async def get_pcrfans_approximate_team(
        self, session: AsyncSession, id_list: List[int], region: int
    ) -> List[PcrfansCache]:
        need_num = len(id_list)
        matching_ids = (
            select(PcrfansDetail.id)
            .where(PcrfansDetail.unit.in_(id_list))
            .group_by(PcrfansDetail.id)
            .having(func.count(distinct(PcrfansDetail.unit)) >= need_num)
        )
        result = await session.execute(
            select(PcrfansCache)
            .where(
                PcrfansCache.id.in_(matching_ids),
                or_(PcrfansCache.region == region, PcrfansCache.region == 1),
            )
            .limit(100)
        )
        return result.scalars().all()

    @session
    async def get_pcrfans_cache_data_by_enemies(
        self, session: AsyncSession, enemies: str, region: int, days: int = 0
    ) -> List[PcrfansCacheData]:
        sql = select(PcrfansCacheData).where(
            PcrfansCache.enemies == enemies,
            PcrfansCacheData.id == PcrfansCache.id,
            or_(PcrfansCache.region == region, PcrfansCache.region == 1),
        )
        if days > 0:
            cutoff = int(time.time()) - days * 86400
            sql = sql.where(PcrfansCacheData.timestamp >= cutoff)
        sql = sql.limit(100)
        result = await session.execute(sql)
        return result.scalars().all()

    @session
    async def get_pcrfans_cache_data_by_regions(
        self, session: AsyncSession, enemies: str, regions: List[int]
    ) -> List[PcrfansCacheData]:
        """先查本区和全服缓存，再按顺序使用第一个有结果的其他区服。"""
        if not regions:
            return []
        priorities = {region: rank for rank, region in enumerate(dict.fromkeys(regions))}
        priorities[1] = 0
        priority = case(priorities, value=PcrfansCache.region)
        result = await session.execute(
            select(priority, PcrfansCacheData)
            .join(PcrfansCache, PcrfansCacheData.id == PcrfansCache.id)
            .where(
                PcrfansCache.enemies == enemies,
                PcrfansCache.region.in_(priorities),
            )
            .order_by(priority)
            .limit(100)
        )
        rows = result.all()
        if not rows:
            return []
        best_priority = rows[0][0]
        return [row for rank, row in rows if rank == best_priority]

    @session
    async def get_pcrfans_cache_data_by_id(
        self, session: AsyncSession, enemies_id: int
    ) -> List[PcrfansCacheData]:
        result = await session.execute(
            select(PcrfansCacheData).where(PcrfansCacheData.id == enemies_id).limit(100)
        )
        return result.scalars().all()

    @session
    async def get_pcrfans_cache_data_by_ids(
        self, session: AsyncSession, cache_ids: List[int]
    ) -> Dict[int, List[PcrfansCacheData]]:
        """批量读取作业网缓存，每个防守队最多返回 100 条。"""
        if not cache_ids:
            return {}

        ranked = (
            select(
                PcrfansCacheData,
                func.row_number()
                .over(
                    partition_by=PcrfansCacheData.id,
                    order_by=PcrfansCacheData.attackers,
                )
                .label("position"),
            )
            .where(PcrfansCacheData.id.in_(cache_ids))
            .subquery()
        )
        cache = aliased(PcrfansCacheData, ranked)
        result = await session.scalars(
            select(cache)
            .where(ranked.c.position <= 100)
            .order_by(ranked.c.id, ranked.c.position)
        )
        grouped: Dict[int, List[PcrfansCacheData]] = {}
        for row in result:
            grouped.setdefault(row.id, []).append(row)
        return grouped

    @session
    async def get_all_pcrfans_record(
        self, session: AsyncSession, region: int
    ) -> List[PcrfansCache]:
        result = await session.execute(
            select(PcrfansCache).where(
                or_(
                    PcrfansCache.region == region, PcrfansCache.region == 1
                ),  # 1是全服不区分
            )
        )
        return result.scalars().all()

    @session
    async def add_pcrfans_record(
        self, session: AsyncSession, data: List[AttackData], region: int
    ):
        if not data:
            return

        data_dict: Dict[str, Dict[str, AttackData]] = {}
        for item in data:
            enemies = ids_to_str(item.def_)
            data_dict.setdefault(enemies, {}).setdefault(ids_to_str(item.atk), item)

        cached = await session.scalars(
            select(PcrfansCache)
            .where(
                PcrfansCache.enemies.in_(data_dict),
                PcrfansCache.region.in_((region, 1)),
            )
            .order_by(PcrfansCache.id)
            .with_for_update()
        )
        records: Dict[str, PcrfansCache] = {}
        for record in cached:
            previous = records.get(record.enemies)
            if previous is None or (previous.region != region and record.region == region):
                records[record.enemies] = record

        replaced_ids = [record.id for record in records.values()]
        if replaced_ids:
            await session.execute(
                delete(PcrfansCacheData).where(PcrfansCacheData.id.in_(replaced_ids))
            )
            await session.execute(
                delete(PcrfansDetail).where(PcrfansDetail.id.in_(replaced_ids))
            )

        new_records = [
            PcrfansCache(enemies=enemies, region=region)
            for enemies in data_dict
            if enemies not in records
        ]
        if new_records:
            session.add_all(new_records)
            await session.flush()
            records.update((record.enemies, record) for record in new_records)

        now = int(time.time())
        await session.execute(
            insert(PcrfansCacheData),
            [
                {
                    "id": records[enemies].id,
                    "attackers": attackers,
                    "timestamp": now,
                    "up": item.up,
                    "down": item.down,
                }
                for enemies, items in data_dict.items()
                for attackers, item in items.items()
            ],
        )
        details = [
            {"id": records[enemies].id, "unit": unit}
            for enemies, items in data_dict.items()
            for unit in next(iter(items.values())).def_
        ]
        if details:
            await session.execute(insert(PcrfansDetail), details)

    @session
    async def get_frequent_used_solutions_from_pcrfans(
        self, session: AsyncSession, limit: int = 10
    ) -> List[str]:
        result = await session.execute(
            select(PcrfansCacheData.attackers)
            .where(
                PcrfansCacheData.timestamp
                >= int(time.time()) - 86400 * 30  # 过去30天的数据
            )
            .group_by(PcrfansCacheData.attackers)
            .order_by(func.count(PcrfansCacheData.attackers).desc())
            .limit(limit)
        )
        return result.scalars().all()

    @session
    async def get_frequent_win_solutions_from_mzq(
        self,
        session: AsyncSession,
        limit: int = 50,
        days: Optional[int] = None,
        min_win_rate: float = 0.8,
    ) -> List[str]:
        """
        获取mzq缓存中高胜率队伍

        Args:
            limit: 返回数量限制
            days: 可选的额外查询天数限制
            min_win_rate: 最小胜率要求

        Returns:
            攻击队伍字符串列表，按胜率从高到低排序
        """
        # 计算胜率 = win_count / (win_count + lose_count + timeout_count)
        # 只选择胜率 >= min_win_rate 的队伍
        cutoff = _mzq_cache_cutoff()
        if days is not None:
            cutoff = max(cutoff, int(time.time()) - 86400 * days)
        result = await session.execute(
            select(MzqCache.attackers)
            .where(
                MzqCache.timestamp >= cutoff,
                MzqCache.win_count > 0,  # 至少有一次胜利
            )
            .group_by(MzqCache.attackers)
            .having(
                (
                    func.sum(MzqCache.win_count)
                    / (
                        func.sum(MzqCache.win_count)
                        + func.sum(MzqCache.lose_count)
                        + func.sum(MzqCache.timeout_count)
                    )
                )
                >= min_win_rate
            )
            .order_by(
                (
                    func.sum(MzqCache.win_count)
                    / (
                        func.sum(MzqCache.win_count)
                        + func.sum(MzqCache.lose_count)
                        + func.sum(MzqCache.timeout_count)
                    )
                ).desc(),
                func.count(MzqCache.attackers).desc(),  # 胜率相同时按出现频率排序
            )
            .limit(limit)
        )
        return result.scalars().all()

    @session
    async def get_mzq_team_by_enemies(
        self,
        session: AsyncSession,
        enemies: str,
        region: int = 2,
        min_win_rate: float = 0.8,
        *,
        include_expired: bool = False,
    ) -> List[MzqCache]:
        """获取针对指定敌方队伍的高胜率解决方案"""
        result = await session.scalars(
            self._mzq_exact_statement(enemies, region, min_win_rate, include_expired)
        )
        return list(result)

    @staticmethod
    def _mzq_exact_statement(
        enemies: str, region: int, min_win_rate: float, include_expired: bool
    ):
        total_count = MzqCache.win_count + MzqCache.lose_count + MzqCache.timeout_count
        statement = select(MzqCache).where(
            MzqCache.enemies == enemies,
            MzqCache.region == region,
            MzqCache.win_count > 0,
            total_count > 0,
            MzqCache.win_count >= min_win_rate * total_count,
        )
        if not include_expired:
            statement = statement.where(MzqCache.timestamp >= _mzq_cache_cutoff())
        return (
            statement
            # 先筛选胜率再截断，避免前 100 条低胜率记录遮住有效解。
            .order_by(MzqCache.timestamp.desc(), MzqCache.id.desc())
            .limit(100)
        )

    @session
    async def get_mzq_caches_by_pair_keys(
        self,
        session: AsyncSession,
        pair_keys: List[Tuple[str, str]],
        region: int = 2,
        chunk_size: int = 400,
    ) -> Dict[Tuple[str, str], MzqCache]:
        """按 (attackers, enemies) 批量查询仍有效的模拟结果。"""
        if not pair_keys:
            return {}
        unique_pairs = list(dict.fromkeys(pair_keys))
        out: Dict[Tuple[str, str], MzqCache] = {}
        cutoff = _mzq_cache_cutoff()
        for i in range(0, len(unique_pairs), chunk_size):
            chunk = unique_pairs[i : i + chunk_size]
            _result = await session.execute(
                select(MzqCache).where(
                    MzqCache.region == region,
                    MzqCache.timestamp >= cutoff,
                    MzqCache.win_count + MzqCache.lose_count + MzqCache.timeout_count > 0,
                    _mzq_pair_filter(chunk),
                )
            )
            _keep_latest_mzq_rows(out, _result.scalars())
        return out

    @session
    async def get_mzq_approximate_team(
        self, session: AsyncSession, id_list: List[int], min_win_rate: float = 0.5
    ) -> List[MzqCache]:
        """获取近似解，返回高胜率队伍"""
        matching_ids = (
            select(MzqDetail.id)
            .where(MzqDetail.unit.in_(id_list))
            .group_by(MzqDetail.id)
            .having(func.count(distinct(MzqDetail.unit)) >= len(id_list))
        )
        result = await session.execute(
            self._mzq_approximate_teams_statement(matching_ids, min_win_rate)
        )
        return list(result.scalars().all())

    @session
    async def get_mzq_approximate_teams(
        self,
        session: AsyncSession,
        lineups: List[List[int]],
        min_win_rate: float = 0.5,
    ) -> List[List[MzqCache]]:
        """一次查询多组近似解，每组保留自己的 100 条上限。"""
        if not lineups:
            return []
        return await self._execute_mzq_statements(
            session, self._mzq_approximate_statements(lineups, min_win_rate)
        )

    @session
    async def get_mzq_exact_and_approximate(
        self,
        session: AsyncSession,
        enemies: str,
        lineups: List[List[int]],
        region: int,
        *,
        include_expired: bool = False,
    ) -> Tuple[List[MzqCache], List[List[MzqCache]]]:
        """一次取出实际防守队及每种换人情况的模拟记录。"""
        exact = self._mzq_exact_statement(enemies, region, 0.8, include_expired)
        approximate = self._mzq_approximate_statements(lineups, 0.5) if lineups else []
        exact_rows, *approximate_rows = await self._execute_mzq_statements(
            session, [exact, *approximate]
        )
        exact_rows.sort(key=lambda row: (row.timestamp, row.id), reverse=True)
        return exact_rows, approximate_rows

    def _mzq_approximate_statements(self, lineups: List[List[int]], min_win_rate: float):
        units = sorted({unit for lineup in lineups for unit in lineup})
        # 共用一次明细表扫描和分组，每个分支仍独立限制结果数量。
        match_counts = (
            select(
                MzqDetail.id,
                *(func.count().filter(MzqDetail.unit.in_(lineup)) for lineup in lineups),
            )
            .where(MzqDetail.unit.in_(units))
            .group_by(MzqDetail.id)
            .cte()
        )
        statements = []
        for index, lineup in enumerate(lineups):
            matching_ids = select(match_counts.c.id).where(
                match_counts.c[index + 1] >= max(1, len(lineup))
            )
            statements.append(
                self._mzq_approximate_teams_statement(matching_ids, min_win_rate)
            )
        return statements

    @staticmethod
    async def _execute_mzq_statements(session: AsyncSession, statements):
        branches = []
        for index, statement in enumerate(statements):
            matches = statement.with_only_columns(MzqCache.id).subquery()
            branches.append(select(literal(index).label("lineup_index"), matches.c.id))
        matches = union_all(*branches).subquery()
        result = await session.execute(
            select(matches.c.lineup_index, MzqCache)
            .select_from(matches)
            .join(MzqCache, MzqCache.id == matches.c.id)
        )
        grouped = [[] for _ in statements]
        for index, record in result:
            grouped[index].append(record)
        return grouped

    @staticmethod
    def _mzq_approximate_teams_statement(matching_ids, min_win_rate: float):
        total_count = MzqCache.win_count + MzqCache.lose_count + MzqCache.timeout_count
        return (
            select(MzqCache)
            .where(
                MzqCache.id.in_(matching_ids),
                MzqCache.timestamp >= _mzq_cache_cutoff(),
                MzqCache.win_count > 0,
                total_count > 0,
                MzqCache.win_count >= min_win_rate * total_count,
            )
            .limit(100)
        )

    @session
    async def add_mzq_records(
        self,
        session: AsyncSession,
        results: List[MzqBattleResult],
        region: int = 2,
        chunk_size: int = 400,
    ) -> None:
        """批量写入/更新 mzq 模拟结果，单事务一次往返完成。

        - 一次性 SELECT 已存在 (attackers, enemies) 行
        - 直接修改 ORM 对象属性（依赖单 session 的脏标记）
        - 新增行集中 add，flush 一次拿 ID 后批量插 MzqDetail
        - 同批 (attackers, enemies) 重复时以最后一条为准
        """
        if not results:
            return

        latest: Dict[Tuple[str, str], MzqBattleResult] = {}
        for r in results:
            key = (ids_to_str(r.attackers), ids_to_str(r.enemies))
            latest[key] = r

        pairs = list(latest.keys())
        existing: Dict[Tuple[str, str], MzqCache] = {}
        for i in range(0, len(pairs), chunk_size):
            chunk = pairs[i : i + chunk_size]
            _result = await session.execute(
                select(MzqCache).where(
                    MzqCache.region == region,
                    _mzq_pair_filter(chunk),
                )
            )
            _keep_latest_mzq_rows(existing, _result.scalars())

        now_ts = int(time.time())
        new_caches: List[Tuple[MzqCache, List[int]]] = []
        for (atk_s, en_s), r in latest.items():
            if row := existing.get((atk_s, en_s)):
                row.timestamp = now_ts
                row.win_count = r.win_count
                row.lose_count = r.lose_count
                row.timeout_count = r.timeout_count
                row.battle_frames = r.battle_frames
            else:
                cache = MzqCache(
                    enemies=en_s,
                    attackers=atk_s,
                    region=region,
                    timestamp=now_ts,
                    win_count=r.win_count,
                    lose_count=r.lose_count,
                    timeout_count=r.timeout_count,
                    battle_frames=r.battle_frames,
                )
                session.add(cache)
                new_caches.append((cache, list(r.enemies)))

        if new_caches:
            await session.flush()
            session.add_all(
                [
                    MzqDetail(id=cache.id, unit=unit_id)
                    for cache, enemies_list in new_caches
                    for unit_id in enemies_list
                ]
            )


pcr_sqla = PCRDatabase(db_config.pcr_url)
arena_sqla = ArenaDatabase(db_config.effective_arena_url)
