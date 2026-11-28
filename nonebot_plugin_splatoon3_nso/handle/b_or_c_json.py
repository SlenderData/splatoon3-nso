"""对战/打工数据的结构化json输出(/last j, /push j)

字段取自 SplatNet3 GraphQL 响应，与图片上展示的内容保持一致，但不包含图片、链接与html
"""
import re
from datetime import datetime as dt, timedelta

from .b_or_c_tools import get_b_point_and_process, get_x_power_and_process, PushStatistics
from .battle import get_open_power_info
from .utils import get_game_sp_id_and_name, dict_b_mode_trans, get_badges_point
from ..data.data_source import model_get_top_player, model_get_max_power_top_all, model_get_login_user_by_sp_code, \
    model_get_user_friend
from ..s3s.splatoon import Splatoon

# 打工潮位
DICT_WATER_LEVEL = {0: "退潮", 1: "平潮", 2: "涨潮"}
# 祭典模式id
DICT_FEST_MODE_ID = {"VnNNb2RlLTY=": "OPEN", "VnNNb2RlLTg=": "TRI_COLOR"}
# 祭典十倍/百倍/三百三十三倍对战
DICT_DRAGON_MATCH = {"DECUPLE": 10, "DRAGON": 100, "DOUBLE_DRAGON": 333}


def _to_china_time(utc_str: str) -> str | None:
    """SplatNet3 的 UTC 时间转为 +08:00 的 ISO 时间"""
    try:
        t = dt.strptime(utc_str, '%Y-%m-%dT%H:%M:%SZ') + timedelta(hours=8)
        return t.strftime('%Y-%m-%dT%H:%M:%S+08:00')
    except Exception:
        return None


def _to_number(value):
    """'+8' / 8 / '-3' 转为数字，无法转换时返回None"""
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return None


def _get_player_tags(player_code: str, player_name: str, is_myself: bool) -> dict:
    """玩家是否为bot登录用户、是否为某个登录用户的好友"""
    if is_myself:
        return {"is_bot_user": True, "is_friend": False}
    is_bot_user = bool(model_get_login_user_by_sp_code(player_code))
    is_friend = False
    if not is_bot_user:
        is_friend = bool(model_get_user_friend(player_name))
    return {"is_bot_user": is_bot_user, "is_friend": is_friend}


def _get_player_rank(p: dict, player_code: str, is_myself: bool) -> dict | None:
    """玩家榜单信息，优先级与图片一致：X五百强 > 活动/祭典榜(仅他人) > 徽章估分(高于前者时)"""
    rank = None
    power = 0
    top_user = model_get_top_player(player_code)
    if top_user:
        power = float(top_user.power or 0)
        rank = {"type": "x_top500", "region": "us" if '-a:' in top_user.top_type else "jp",
                "rank": _to_number(top_user.rank), "power": power, "weapon": str(top_user.weapon or "") or None}
    if not power and not is_myself:
        top_all = model_get_max_power_top_all(player_code)
        if top_all:
            power = float(top_all.power or 0)
            rank = {"type": "fest_top" if top_all.top_type.startswith('Fest') else "event_top",
                    "power": power, "weapon": str(top_all.weapon or "") or None}

    badges_list = [b.get('id') for b in ((p.get('nameplate') or {}).get('badges') or [])
                   if b and (b.get('image') or {}).get('url')]
    area, ranking, max_badge, badge_point = get_badges_point(badges_list)
    if badge_point > power:
        rank = {"type": "badge_estimate", "region": "us" if area == "e" else "jp",
                "rank": None if ranking == "2000+" else _to_number(ranking), "power": badge_point}
    return rank


def _get_battle_player(p: dict, mask: bool) -> dict:
    """对战中一名玩家的数据"""
    result = p.get('result') or {"kill": 0, "death": 0, "assist": 0, "special": 0}
    kill_total = result['kill']  # SplatNet3的kill包含助攻
    assist = result['assist']
    kill = kill_total - assist
    death = result['death']
    kd = 0 if kill == 0 else kill / (death or 1)

    is_myself = bool(p.get('isMyself'))
    player_code, player_name = get_game_sp_id_and_name(p)
    weapon = p.get('weapon') or {}

    player = {
        "name": player_name,
        "player_code": player_code,
        "is_myself": is_myself,
        **_get_player_tags(player_code, player_name, is_myself),
        "weapon": weapon.get('name'),
        "sub_weapon": (weapon.get('subWeapon') or {}).get('name'),
        "special_weapon": (weapon.get('specialWeapon') or {}).get('name'),
        "kill": kill,
        "assist": assist,
        "kill_total": kill_total,
        "death": death,
        "kd": round(kd, 2),
        "special": result['special'],
        "paint": p.get('paint'),
        "rank": _get_player_rank(p, player_code, is_myself),
    }
    if mask and not is_myself:
        player.update({"name": None, "player_code": None})
    return player


async def get_battle_json(b_info, battle_detail, idx=0, splatoon: Splatoon = None, mask=False,
                          push_statistics: PushStatistics = None) -> dict:
    """获取对战信息的结构化数据"""
    battle_detail = battle_detail['data']['vsHistoryDetail'] or {}
    mode = battle_detail['vsMode']['mode']
    bankara_match = (battle_detail.get('bankaraMatch') or {}).get('mode') or ''

    # 比赛类型(开放/挑战/活动名/三色)
    match_type = bankara_match or None
    fest_match = battle_detail.get('festMatch') or {}
    if mode == "FEST":
        match_type = DICT_FEST_MODE_ID.get(battle_detail['vsMode']['id'], "CHALLENGE")
    elif mode == "LEAGUE":
        match_type = ((battle_detail.get('leagueMatch') or {}).get('leagueMatchEvent') or {}).get('name')

    # 真格点数 / X赛分数变化 与 挑战进度
    point = 0
    progress = None
    x_power = None
    if bankara_match:
        point, b_process = await get_b_point_and_process(battle_detail, bankara_match=bankara_match,
                                                         splatoon=splatoon, idx=idx)
        progress = b_process or None
    elif battle_detail.get('xMatch'):
        x_str, x_process = await get_x_power_and_process(battle_detail, splatoon, idx=idx)
        progress = x_process or None
        # 形如 "+12.30 (2100.00)"
        m = re.match(r'^([+-]?[\d.]+) \(([\d.]+)\)$', str(x_str))
        if m:
            x_power = {"change": float(m.group(1)), "current": float(m.group(2))}

    # 开放/活动/祭典战力
    power = None
    if not mask:
        power_info = await get_open_power_info(battle_detail, splatoon=splatoon, push_statistics=push_statistics)
        if power_info:
            last_power = power_info["last_power"]
            power = {
                "current": power_info["power"],
                "last": last_power,
                "change": round(power_info["power"] - last_power, 2) if last_power else None,
                "max_during_push": power_info["max_power"] if push_statistics else None,
            }

    # 队伍
    teams = [battle_detail['myTeam']] + (battle_detail.get('otherTeams') or [])
    teams_json = []
    for team in sorted(teams, key=lambda x: x['order']):
        result = team.get('result') or {}
        players = [_get_battle_player(p, mask) for p in team['players']]
        powers = [p["rank"]["power"] for p in players if p["rank"] and p["rank"].get("power")]
        team_json = {
            "order": team['order'],
            "is_my_team": team is battle_detail['myTeam'],
            "judgement": team.get('judgement'),
            "score": result.get('score'),
            "paint_ratio": result.get('paintRatio'),
            "rank_power_avg": round(sum(powers) / len(powers), 1) if powers else None,
            "players": players,
        }
        if mode == "FEST":
            team_json["fest_team_name"] = team.get('festTeamName')
        teams_json.append(team_json)

    data = {
        "type": "battle",
        "id": battle_detail.get('id'),
        "mode": mode,
        "mode_name": dict_b_mode_trans.get(mode, mode),
        "match_type": match_type,
        "match_type_name": dict_b_mode_trans.get(match_type, match_type) if match_type else None,
        "rule": battle_detail['vsRule']['name'],
        "stage": battle_detail['vsStage']['name'],
        "judgement": battle_detail['judgement'],
        "knockout": battle_detail.get('knockout'),
        "udemae": b_info.get('udemae') or None,
        "point_change": None if mask else _to_number(point),
        "progress": progress,
        "x_power": None if mask else x_power,
        "power": power,
        "fest": {"contribution": fest_match.get('contribution'),
                 "multiplier": DICT_DRAGON_MATCH.get(fest_match.get('dragonMatchType'), 1)} if mode == "FEST" else None,
        "awards": [{"name": a['name'], "rank": a['rank']} for a in battle_detail.get('awards') or []],
        "duration": battle_detail.get('duration'),
        "played_time": _to_china_time(battle_detail.get('playedTime', '')),
        "teams": teams_json,
    }

    if push_statistics:
        # 与图片模式一致：X赛的分数变更不计入点数统计
        push_statistics.set_battle_st(battle_detail, point if bankara_match else 0)
        b = push_statistics.battle
        if b.total:
            data["push_statistics"] = {"total": b.total, "win": b.win, "lose": b.lose, "kill": b.k,
                                       "assist": b.a, "death": b.d, "successive": b.successive}
    return data


def _get_coop_player(p: dict, wave_results: list, is_myself: bool, mask: bool) -> dict:
    """打工中一名玩家的数据"""
    special = (p.get('specialWeapon') or {}).get('name')
    # 每人每局有2次大招，统计剩余次数
    special_used = sum(1 for w in wave_results for s in (w.get('specialWeapons') or []) if s.get('name') == special)
    player_code, player_name = get_game_sp_id_and_name(p['player'])
    player = {
        "name": player_name,
        "player_code": player_code,
        "is_myself": is_myself,
        **_get_player_tags(player_code, player_name, is_myself),
        "uniform": ((p['player'].get('uniform') or {}).get('name')),
        "weapons": [w.get('name') for w in p.get('weapons') or []],
        "special_weapon": special,
        "special_remaining": max(0, 2 - special_used) if special else None,
        "defeat_enemy": p.get('defeatEnemyCount'),
        "golden_deliver": p.get('goldenDeliverCount'),
        "golden_assist": p.get('goldenAssistCount'),
        "deliver": p.get('deliverCount'),
        "rescue": p.get('rescueCount'),
        "rescued": p.get('rescuedCount'),
    }
    if mask and not is_myself:
        player.update({"name": None, "player_code": None})
    return player


def get_coop_json(coop_info, coop_detail, coop_defeat=None, mask=False,
                  push_statistics: PushStatistics = None) -> dict:
    """获取打工信息的结构化数据"""
    detail = coop_detail['data']['coopHistoryDetail']
    wave_cnt = 5 if detail.get('rule') == 'TEAM_CONTEST' else 3
    wave_results = detail['waveResults'][:wave_cnt]

    waves = []
    for w in wave_results:
        waves.append({
            "wave": w['waveNumber'],
            "deliver": w.get('teamDeliverCount'),
            "quota": w.get('deliverNorm'),
            "golden_appear": w.get('goldenPopCount'),
            "water_level": DICT_WATER_LEVEL.get(w.get('waterLevel'), w.get('waterLevel')),
            "event": (w.get('eventWave') or {}).get('name'),
            "specials": [s['name'] for s in w.get('specialWeapons') or []],
        })

    boss = None
    if detail.get('bossResult'):
        boss_name = detail['bossResult']['boss']['name']
        scale = detail.get('scale') or {}
        boss = {
            "name": boss_name,
            "defeated": detail['bossResult']['hasDefeatBoss'],
            "scale": {"gold": scale.get('gold'), "silver": scale.get('silver'), "bronze": scale.get('bronze')},
            "total_defeat": _to_number((coop_defeat or {}).get("defeat_boss", {}).get(boss_name)),
        }

    enemies = []
    for e in detail.get('enemyResults') or []:
        name = (e.get('enemy') or {}).get('name')
        enemies.append({
            "name": name,
            "appear": e.get('popCount'),
            "team_defeat": e.get('teamDefeatCount'),
            "my_defeat": e.get('defeatCount'),
            "total_defeat": _to_number((coop_defeat or {}).get("defeat_enemy", {}).get(name)),
        })

    players = [_get_coop_player(detail['myResult'], wave_results, is_myself=True, mask=mask)]
    players += [_get_coop_player(p, wave_results, is_myself=False, mask=mask) for p in detail['memberResults']]

    data = {
        "type": "coop",
        "id": detail.get('id'),
        "rule": detail.get('rule'),
        "stage": detail['coopStage']['name'],
        "clear": detail['resultWave'] == 0,
        "result_wave": detail['resultWave'],  # 0为通关，-1为掉线，其余为失败的波数
        "danger_rate": detail.get('dangerRate'),
        "grade": (detail.get('afterGrade') or {}).get('name'),
        "grade_point": detail.get('afterGradePoint'),
        "job_point": detail.get('jobPoint'),
        "coop_point": _to_number(coop_info.get('coop_point')),
        "highest_eggs": _to_number(coop_info.get('coop_highest_eggs')),
        "smell_meter": detail.get('smellMeter'),
        "total_deliver": sum(w.get('teamDeliverCount') or 0 for w in wave_results),
        "waves": waves,
        "boss": boss,
        "players": players,
        "enemies": enemies,
        "played_time": _to_china_time(detail.get('playedTime', '')),
    }

    if push_statistics:
        push_statistics.set_coop_st(detail)
        c = push_statistics.coop
        if c.total:
            data["push_statistics"] = {"total": c.total, "win": c.win, "boss": c.boss, "boss_kill": c.boss_kill}
    return data
