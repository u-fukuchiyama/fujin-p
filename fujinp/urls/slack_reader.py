"""
slack_reader.py
ウラルス用 Slack APIユーティリティ
パーマリンクURLからメッセージ前後を取得する
"""
import re
import logging
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError


def parse_slack_url(url):
    """
    SlackパーマリンクURLからチャンネルIDとtsを抽出する
    対応形式:
      https://xxx.slack.com/archives/C03C19L0HE1/p1777515592212429
      https://app.slack.com/client/T0330NAAX6V/C03C19L0HE1
    戻り値: {'channel_id': ..., 'ts': ...} or None
    """
    # パーマリンク形式
    m = re.search(r'/archives/([A-Z0-9]+)/p(\d+)', url)
    if m:
        channel_id = m.group(1)
        raw_ts = m.group(2)
        # p1777515592212429 → 1777515592.212429
        ts = raw_ts[:-6] + '.' + raw_ts[-6:]
        return {'channel_id': channel_id, 'ts': ts, 'type': 'permalink'}

    # チャンネルURL形式（app.slack.com/client/T.../C...）
    m = re.search(r'/client/[A-Z0-9]+/([A-Z0-9]+)', url)
    if m:
        return {'channel_id': m.group(1), 'ts': None, 'type': 'channel'}

    return None


def fetch_slack_messages(token, url, context=5):
    """
    SlackのURLからメッセージを取得する
    - パーマリンク: 対象メッセージ前後 context件
    - チャンネルURL: 最新 context*2件
    戻り値: {'ok': True, 'messages': [...], 'target_ts': ...} or {'ok': False, 'error': ...}
    """
    parsed = parse_slack_url(url)
    if not parsed:
        return {'ok': False, 'error': 'URLの解析に失敗しました'}

    client = WebClient(token=token)
    channel_id = parsed['channel_id']
    target_ts = parsed.get('ts')

    try:
        if target_ts:
            # 対象メッセージの前後を取得
            # oldest: target_ts より少し前
            # latest: target_ts より少し後
            ts_float = float(target_ts)
            oldest = str(ts_float - 3600 * 24)  # 1日前
            latest = str(ts_float + 3600 * 24)  # 1日後

            result = client.conversations_history(
                channel=channel_id,
                oldest=oldest,
                latest=latest,
                inclusive=True,
                limit=50
            )
            messages = result.get('messages', [])

            # target_tsに最も近いメッセージを中心にcontext件抽出
            target_idx = None
            for i, msg in enumerate(messages):
                if abs(float(msg.get('ts', 0)) - ts_float) < 1.0:
                    target_idx = i
                    break

            if target_idx is not None:
                start = max(0, target_idx - context)
                end = min(len(messages), target_idx + context + 1)
                messages = messages[start:end]
            else:
                messages = messages[:context * 2]

        else:
            # チャンネルの最新メッセージ
            result = client.conversations_history(
                channel=channel_id,
                limit=context * 2
            )
            messages = result.get('messages', [])

        # ユーザーID→表示名の解決
        user_ids = set(m.get('user', '') for m in messages if m.get('user'))
        user_names = {}
        for uid in user_ids:
            try:
                info = client.users_info(user=uid)
                profile = info['user']['profile']
                user_names[uid] = (
                    profile.get('display_name') or
                    profile.get('real_name') or
                    uid
                )
            except Exception:
                user_names[uid] = uid

        # メッセージを整形
        formatted = []
        for msg in reversed(messages):  # 古い順に並べ直す
            ts = msg.get('ts', '')
            ts_float = float(ts) if ts else 0
            import datetime
            from pytz import timezone
            JST = timezone('Asia/Tokyo')
            dt = datetime.datetime.fromtimestamp(ts_float, JST).strftime('%Y-%m-%d %H:%M:%S')
            formatted.append({
                'ts': ts,
                'datetime': dt,
                'user': user_names.get(msg.get('user', ''), msg.get('user', '不明')),
                'text': msg.get('text', ''),
                'is_target': target_ts and abs(float(ts) - float(target_ts)) < 1.0,
            })

        return {
            'ok': True,
            'messages': formatted,
            'target_ts': target_ts,
            'channel_id': channel_id,
        }

    except SlackApiError as e:
        error = e.response.get('error', str(e))
        logging.error("Slack API error: %s", error)
        # エラーメッセージを日本語化
        error_ja = {
            'channel_not_found': 'チャンネルが見つかりません（アクセス権限がない可能性があります）',
            'not_in_channel': 'このチャンネルにアクセスする権限がありません',
            'invalid_auth': 'Slack認証トークンが無効です',
            'token_revoked': 'Slackトークンが無効化されています',
        }.get(error, error)
        return {'ok': False, 'error': error_ja}
    except Exception as e:
        logging.error("slack_reader error: %s", e)
        return {'ok': False, 'error': str(e)}
