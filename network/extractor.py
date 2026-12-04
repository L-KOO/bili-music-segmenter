import os.path
import requests
import yaml
import time
import glob
import re
from datetime import datetime
import logging
import json
from urllib.parse import urlparse
from urllib.parse import parse_qs

from network.wbi import get_query
from network.constants import DEFAULT_UI
from network.cookieformatter import biliup_to_string

# 新增：存储已存在且包含关键词和特定日期的视频信息
existing_keyword_dates = set()
# 关键词
KEYWORD = '[歌切] [koeiil]'
# 日期正则表达式
DATE_REGEX = r'(\d{4}-\d{2}-\d{2})'

'''
from inaConstant import EXTRACTORS
EXTRACTORS['glob']().extract(r'D:\tmp\ytd\convert2music\*.mp3')
EXTRACTORS['biliepisode']().extract('https://www.bilibili.com/video/BV1zP411V7ap')

'''
DEFAULT_OUTDIR = r'D:\tmp\ytd\convert2music'
TIMESTAMP_ASSIST_DIR = r"D:\tmp\ytd\timstamp.ini"
RAM_LIMIT = 15000
DEFAULT_BILIUP_LINE = 'kodo'

WATCHER_CONFIG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))),
    'configs',
    'biliWatcher.yaml')
DLWATCHER_CONFIG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))),
    'configs',
    'biliDLWatcher.yaml')
NOUPWATCHER_CONFIG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))),
    'configs',
    'noupWatcher.yaml')
WRAPPER_CONFIG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))),
    'configs',
    'biliWrapper.json')
INASEGED_DIR = os.path.join(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))),
    'inaseged.yaml')


def initialize_config(
        config_dir: str,
        default: dict = {},
        reset: bool = False) -> dict:
    if not os.path.isfile(config_dir) or reset:
        save_config(config_dir, default)
        return default


def load_config(config_dir: str, default: dict = {}, encoding: str = 'utf-8') -> dict:
    try:
        try:
            return yaml.safe_load(open(config_dir, 'r', encoding=encoding))
        except FileNotFoundError:
            return yaml.safe_load(open(config_dir + '.old', 'r', encoding=encoding))
    except BaseException:
        return initialize_config(config_dir, default, reset=True)


# ============================================================================
# 配置文件的注释与主播名识别
#
# 背景：原来的 save_config 用 yaml.dump() 整体重写配置，YAML 注释会全部丢失。
# 所以注释不能写成 YAML 注释，而是存在每项的 hinter 字段里，
# 由这里的 render_config() 手工渲染成「注释 + 配置」的文本。
#
# hinter 保留用户手写的内容；为空时自动识别 URL 对应的主播名填进去。
# ============================================================================

_BILI_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'


def _bili_space_name(url):
    """从 B 站空间链接解析 UID 并查询主播名。失败返回 None。"""
    try:
        m = re.search(r'space\.bilibili\.com/(\d+)', url)
        if not m:
            return None
        uid = m.group(1)
        api = 'https://api.bilibili.com/x/space/acc/info?mid=' + uid
        headers = {'User-Agent': _BILI_UA,
                   'Referer': 'https://space.bilibili.com/' + uid}
        r = requests.get(api, headers=headers, timeout=15)
        j = r.json()
        if j.get('code') == 0:
            return j['data']['name']
    except Exception as e:
        logging.warning(['识别 B 站主播名失败', url, repr(e)])
    return None


def _acfun_name(url):
    """从 A 站用户链接解析 UID 并查询主播名。失败返回 None。"""
    try:
        m = re.search(r'acfun\.cn/u/(\d+)', url)
        if not m:
            return None
        uid = m.group(1)
        api = ('https://www.acfun.cn/rest/pc-direct/user/userInfo'
               '?userId=' + uid)
        headers = {'User-Agent': _BILI_UA,
                   'Referer': 'https://www.acfun.cn/'}
        r = requests.get(api, headers=headers, timeout=15)
        j = r.json()
        name = (j.get('profile') or {}).get('name')
        if name:
            return name
    except Exception as e:
        logging.warning(['识别 A 站主播名失败', url, repr(e)])
    return None


def resolve_hinter(item):
    """算出一项该显示什么说明。

    优先级：用户手写的 hinter > 自动识别的链接名 > extractor 类型说明。
    """
    existing = (item.get('hinter') or '').strip()
    if existing:
        return existing

    url = str(item.get('url') or '')
    extractor = item.get('extractor') or ''

    is_url = url.startswith('http://') or url.startswith('https://')
    if not is_url:
        return '本地录播目录'

    if 'space.bilibili.com' in url:
        name = _bili_space_name(url)
        # 识别失败返回空串：不把「未识别」写死进配置，下次运行还会重试
        return ('B站 ' + name) if name else ''
    if 'acfun.cn' in url:
        name = _acfun_name(url)
        return ('A站 ' + name) if name else ''
    return extractor or ''


def _yaml_scalar(v):
    """转成 YAML 里安全的标量写法。"""
    if v is None:
        return 'null'
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    s = str(v)
    if s == '':
        return 'null'
    special = set(':#{}[]&*!|>\'"%@`')
    if any(c in s for c in special) or s != s.strip():
        out = s.replace('\\', '\\\\').replace('"', '\\"')
        return '"' + out + '"'
    return s


HEADER = (
    '# ' + '=' * 74 + '\n'
    '# 切歌源配置 —— 决定「从哪里找录播来切」\n'
    '#\n'
    '# 每条是一个数据源。hinter 字段是这条源的说明（主播名），\n'
    '# 可以手改；留空时程序会自动识别链接对应的主播名填进来。\n'
    '#\n'
    '# 字段说明：\n'
    '#   extractor  取源方式：glob / biliuserupload / biliseries.new /\n'
    '#              biliuserupload.new / acfunuser\n'
    '#   url        取源地址。glob 填目录通配符，其他填主页或合集链接\n'
    '#   filter     标题过滤：null / karaoke / hachi / nopart / nogame /\n'
    '#              no-song-cut / song_from_stream\n'
    '#   last_url   上次处理到的位置，程序自动维护，不要手改\n'
    '#   hinter     这条源的说明，留空自动填主播名\n'
    '#\n'
    '# 注意：本文件由程序自动重写，这些注释会被保留（说明存在 hinter 字段），\n'
    '#      但字段顺序与缩进会按程序格式重建。\n'
    '# ' + '=' * 74 + '\n'
    '\n'
)


def render_config(watch_list):
    """把配置渲染成带注释的 YAML 文本。

    每项上方写该源的说明（主播名），下面是该源的字段。
    这样即使程序反复重写配置，说明也不会丢。
    """
    lines = [HEADER]
    for item in watch_list:
        hinter = item.get('hinter') or ''
        lines.append('# ---- ' + (hinter if hinter else '（未命名源）') + ' ----')
        lines.append('- extractor: ' + _yaml_scalar(item.get('extractor')))
        lines.append('  url: ' + _yaml_scalar(item.get('url')))
        lines.append('  filter: ' + _yaml_scalar(item.get('filter')))
        lines.append('  hinter: ' + (_yaml_scalar(hinter) if hinter else '""'))
        lines.append('  last_url: ' + _yaml_scalar(item.get('last_url')))
        lines.append('')
    return '\n'.join(lines)


def save_config(config_dir: str, default: dict = {}) -> None:
    try:
        os.replace(config_dir, config_dir + '.old', )
    except FileNotFoundError:
        pass
    if isinstance(default, list):
        for item in default:
            resolved = resolve_hinter(item)
            # 只写非空结果：识别失败时保持原样（空），下轮再试
            if resolved:
                item['hinter'] = resolved
            else:
                item.setdefault('hinter', '')
        text = render_config(default)
    else:
        text = yaml.dump(default, allow_unicode=True, sort_keys=False)
    with open(config_dir, 'w', encoding='utf-8') as f:
        f.write(text)


def bkup_config(config_dir: str, encoding: str = 'utf-8', backup_day: int = 7) -> None:
    try:
        c = yaml.safe_load(open(config_dir, 'r', encoding=encoding))
        if 'created-time' not in c:
            c['created-time'] = datetime.now().strftime(r'%Y-%m-%d')
            save_config(config_dir, c)
        elif (datetime.now() -
              datetime.strptime(c['created-time'], '%Y-%m-%d')).days > backup_day:
            os.makedirs('backup', exist_ok=True)
            save_config(
                f"{os.path.splitext(config_dir)[0]}_{c['created-time']}.{os.path.splitext(config_dir)[1]}",
                c
            )
            os.remove(config_dir)
            os.remove(config_dir + '.old')
    except Exception:
        pass


class Extractor():
    _VALID_URL = r'(?P<some_name>.+)'
    _GROUPED_BY = ['some_name']
    _API = r'some_url{}'

    def extract_API(self, *args, **kwargs):
        raise Exception('not defined!')

    def extract(self, url: str, last_url: str = None):
        try:
            matched = re.compile(self._VALID_URL).match(
                url).group(*self._GROUPED_BY)
        except AttributeError:
            logging.error((self._VALID_URL, url, 'does not match!'))
            raise
        if not self.url_valid(last_url):
            last_url = True
        if type(matched) is str:
            matched = [matched]
        return self.extract_API(
            *matched,
            stop_after=last_url,
        )

    def url_valid(self, *args, **kwargs):
        return True


class InfoExtractor(Extractor):
    '''
    copied from ytdlp 
    '''

    def extract_API(
            self,
            *args,
            stop_after: str = None,
            time_wait=0.5,
            headers: dict = DEFAULT_UI) -> list:
        r = []
        for i in range(999):
            logging.debug(
                ['extract API', self._API.format(*args, page=str(i + 1))])
            k = requests.get(self._API.format(
                *args, page=str(i + 1)), headers=headers)
            parsed, return_signal = self.parse_json(
                json_obj=k, stop_after=stop_after)
            r += parsed
            if return_signal:
                return r
            time.sleep(time_wait)
        return r

    def parse_json(self, json_obj, **kwargs):
        raise Exception()


class BiliInfoExtractor(InfoExtractor):

    def url_valid(self, stop_after):
        try:
            bvid = re.compile(
                r'https?://www.bilibili\.com/video/(?P<bvid>BV.+)\?*.*').match(str(stop_after)).group('bvid')
            logging.debug(['extracted bvid', bvid, 'from', stop_after])
            if -404 == requests.get(f'https://api.bilibili.com/x/player/pagelist?bvid={bvid}&jsonp=jsonp', headers=DEFAULT_UI).json()['code']:  # noqa: E501
                logging.warning(
                    f'{bvid} is not a valid URL; setting extractor to \
                        prime to the most recent URL.')
                return False
            return True
        except AttributeError:
            return True


class BilibiliChannelSeriesIE(BiliInfoExtractor):
    # https://space.bilibili.com/592726738/channel/seriesdetail?sid=2357741&ctype=0
    _VALID_URL = r'https?://space.bilibili\.com/(?P<userid>\d+)/channel/seriesdetail.+sid=(?P<listid>\d+)'  # noqa: E501
    _GROUPED_BY = ['userid', 'listid']
    _API = r'https://api.bilibili.com/x/series/archives?mid={}&series_id={}&only_normal=true&sort=desc&pn={page}&ps=30'  # noqa: E501

    def parse_json(self, json_obj: dict, stop_after: bool = None) -> tuple:
        r = []
        for i in json_obj.json()['data']['archives']:
            title = i['title']
            # 检查标题是否包含关键词
            if KEYWORD in title:
                # 提取日期信息
                date_match = re.search(DATE_REGEX, title)
                if date_match:
                    date = date_match.group(1)
                    # 检查是否已经处理过该日期的视频
                    if (KEYWORD, date) in existing_keyword_dates:
                        continue
                    existing_keyword_dates.add((KEYWORD, date))
            if r'https://www.bilibili.com/video/{}'.format(
                    i['bvid']) == stop_after:
                return r, True
            r.append(
                [title, r'https://www.bilibili.com/video/{}'.format(i['bvid'])])
            if stop_after is True:
                return r, True
        return r, len(r) == 0


class BilibiliChannelSeriesIENew(BilibiliChannelSeriesIE):
    # https://space.bilibili.com/3493085134719196/lists/3865824?type=series
    _VALID_URL = r'https?://space.bilibili\.com/(?P<userid>\d+)/lists/(?P<listid>\d+)\?type=series'  # noqa: E501


class BilibiliEpisodesIE(BiliInfoExtractor):
    # https://www.bilibili.com/video/BV1zP411V7ap
    _VALID_URL = r'https?://www.bilibili\.com/video/(?P<bvid>BV.+)\?*.*'
    _GROUPED_BY = ['bvid']
    _API = r'https://api.bilibili.com/x/player/pagelist?bvid={}&jsonp=jsonp'

    def extract_API(
            self,
            *args,
            stop_after: str = None,
            time_wait=0.5) -> list:
        r = []
        k = requests.get(self._API.format(*args), headers=DEFAULT_UI)
        try:
            parsed, return_signal = self.parse_json(
                json_obj=k, stop_after=stop_after, bvid=args[0])
        except:
            logging.error([self._API.format(*args),
                          'extractor parsing JSON failed'])
            raise
        r += parsed
        if return_signal:
            return r
        time.sleep(time_wait)
        return r

    def parse_json(self, json_obj: dict, bvid: str, stop_after: bool = None) -> tuple:
        r = []
        for i in reversed(json_obj.json()['data']):
            title = i['part']
            # 检查标题是否包含关键词
            if KEYWORD in title:
                # 提取日期信息
                date_match = re.search(DATE_REGEX, title)
                if date_match:
                    date = date_match.group(1)
                    # 检查是否已经处理过该日期的视频
                    if (KEYWORD, date) in existing_keyword_dates:
                        continue
                    existing_keyword_dates.add((KEYWORD, date))
            if r'https://www.bilibili.com/video/{}?p={}'.format(
                    bvid,
                    i['page']) == stop_after:
                return r, True
            r.append(
                [title, r'https://www.bilibili.com/video/{}?p={}'.format(bvid, i['page'])])  # noqa: E501
            if stop_after is True:
                return r, True
        return r, len(r) == 0


class BilibiliChannelCollectionsIE(BiliInfoExtractor):
    _VALID_URL = r'https?://space.bilibili\.com/(?P<userid>\d+)/channel/collectiondetail.+sid=(?P<listid>\d+)'  # noqa: E501
    _GROUPED_BY = ['userid', 'listid']
    _API = r'https://api.bilibili.com/x/polymer/space/seasons_archives_list?mid={}&season_id={}&sort_reverse=false&page_num={page}&page_size=30'  # noqa: E501

    def parse_json(self, json_obj: dict, stop_after: bool = None) -> tuple:
        r = []
        for i in json_obj.json()['data']['archives']:
            title = i['title']
            # 检查标题是否包含关键词
            if KEYWORD in title:
                # 提取日期信息
                date_match = re.search(DATE_REGEX, title)
                if date_match:
                    date = date_match.group(1)
                    # 检查是否已经处理过该日期的视频
                    if (KEYWORD, date) in existing_keyword_dates:
                        continue
                    existing_keyword_dates.add((KEYWORD, date))
            if r'https://www.bilibili.com/video/{}'.format(
                    i['bvid']) == stop_after:
                return r, True
            r.append(
                [title, r'https://www.bilibili.com/video/{}'.format(i['bvid'])])
            if stop_after is True:
                return r, True
        return r, len(r) == 0


class BilibiliChannelCollectionsIENew(BilibiliChannelCollectionsIE):
    _VALID_URL = r'https?://space.bilibili\.com/(?P<userid>\d+)/lists/(?P<listid>\d+)\?type=season'  # noqa: E501


class BilibiliChannelIE(BiliInfoExtractor):

    # r'https?://space.bilibili\.com/(?P<userid>\d+)/'
    _VALID_URL = 'https:\/\/space\.bilibili\.com\/(?P<userid>\d+)'
    _GROUPED_BY = ['userid']
    _API = r'https://api.bilibili.com/x/space/wbi/arc/search?mid={}&pn={page}&jsonp=jsonp&ps=50'  # noqa: E501

    def extract_API(
            self,
            *args,
            stop_after: str = None,
            time_wait=10,
            headers: dict = 0) -> list:
        r = []
        if headers == 0:
            headers = {**DEFAULT_UI, 'cookie': biliup_to_string(), 'referer': 'https://space.bilibili.com' }
        for i in range(999):
            apiurl = self._API.format(*args, page=str(i + 1))
            parsed_url = urlparse(apiurl)
            logging.debug(['extract API', apiurl])
            print(parse_qs(parsed_url.query))
            qs = parse_qs(parsed_url.query)
            qs2 = {key: qs[key][0] for key in qs}
            newapiurl = f'{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{get_query(qs2)}'
            print(['extract API', newapiurl])
            k = requests.get(newapiurl, headers=headers)
            try:
                parsed, return_signal = self.parse_json(
                    json_obj=k, stop_after=stop_after)
            except requests.exceptions.JSONDecodeError:
                print(k.text())
                raise
            r += parsed
            if return_signal:
                return r
            time.sleep(time_wait)
        return r

    def parse_json(self, json_obj: dict, stop_after: bool = None) -> tuple:
        r = []
        try:
            for i in json_obj.json()['data']['list']['vlist']:
                title = i['title']
                # 检查标题是否包含关键词
                if KEYWORD in title:
                    # 提取日期信息
                    date_match = re.search(DATE_REGEX, title)
                    if date_match:
                        date = date_match.group(1)
                        # 检查是否已经处理过该日期的视频
                        if (KEYWORD, date) in existing_keyword_dates:
                            continue
                        existing_keyword_dates.add((KEYWORD, date))
                if r'https://www.bilibili.com/video/{}'.format(
                        i['bvid']) == stop_after:
                    return r, True
                r.append(
                    [title, r'https://www.bilibili.com/video/{}'.format(i['bvid'])])
                if stop_after is True:
                    return r, True
            return r, len(r) == 0
        except KeyError:
            logging.error(['Failed to parse JSON:', json_obj.text])
            return r, True


class localGlob(Extractor):
    '''
    '''
    _VALID_URL = r'(?P<dirname>.+)'
    _GROUPED_BY = []

    def extract_API(
            self,
            *args,
            stop_after: str = None,
            time_wait=0.5) -> list:
        return [['', x] for x in glob.glob(args[0])]


class BilibiliUserUploadIE(BiliInfoExtractor):
    # https://space.bilibili.com/1351761831/upload/video
    _VALID_URL = r'https?://space.bilibili\.com/(?P<userid>\d+)/upload/video'
    _GROUPED_BY = ['userid']
    _API = r'https://api.bilibili.com/x/space/wbi/arc/search?mid={}&pn={page}&jsonp=jsonp&ps=50'

    def extract_API(
            self,
            *args,
            stop_after: str = None,
            time_wait=10,
            headers: dict = 0) -> list:
        r = []
        if headers == 0:
            headers = {**DEFAULT_UI, 'cookie': biliup_to_string()}
        for i in range(999):
            apiurl = self._API.format(*args, page=str(i + 1))
            parsed_url = urlparse(apiurl)
            logging.debug(['extract API', apiurl])
            qs = parse_qs(parsed_url.query)
            qs2 = {key: qs[key][0] for key in qs}
            newapiurl = f'{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{get_query(qs2)}'
            k = requests.get(newapiurl, headers=headers)
            try:
                parsed, return_signal = self.parse_json(
                    json_obj=k, stop_after=stop_after)
            except requests.exceptions.JSONDecodeError:
                print(k.text)
                raise
            r += parsed
            if return_signal:
                return r
            time.sleep(time_wait)
        return r

    def parse_json(self, json_obj: dict, stop_after: bool = None) -> tuple:
        r = []
        try:
            if hasattr(json_obj, 'json'):
                jsonified_json = json_obj.json()
            else:
                jsonified_json = json_obj
            for i in jsonified_json['data']['list']['vlist']:
                title = i['title']
                # 检查标题是否包含关键词
                if KEYWORD in title:
                    # 提取日期信息
                    date_match = re.search(DATE_REGEX, title)
                    if date_match:
                        date = date_match.group(1)
                        # 检查是否已经处理过该日期的视频
                        if (KEYWORD, date) in existing_keyword_dates:
                            continue
                        existing_keyword_dates.add((KEYWORD, date))
                if r'https://www.bilibili.com/video/{}'.format(
                        i['bvid']) == stop_after:
                    return r, True
                r.append(
                    [title, r'https://www.bilibili.com/video/{}'.format(i['bvid'])])
                if stop_after is True:
                    return r, True
            return r, len(r) == 0
        except requests.exceptions.JSONDecodeError:
            json_txt = json_obj.text
            if '"code":-509,' in json_txt:
                logging.warn('triggered code -509')
                return self.parse_json(
                    json.loads(json_txt[json_txt.index('}') + 1:]),
                    stop_after
                )
            raise


def url_filter(r: list, or_keywords: list = [], no_keywords: list = []) -> list:
    '''
    keep item in r if item has one of the or keywords
    '''
    r2 = []
    for i in r:
        # if selecting by containing a keyword: then if that word doesnt appear, skip
        if len(or_keywords) > 0 and True not in [x in i[0] for x in or_keywords]:
            continue
        # if selecting by not including a keyword; if that word does appera, skip
        if (True in [x in i[0] for x in no_keywords]):
            continue
        r2.append(i[1])
    return r2


EXTRACTORS = {
    'biliseries': BilibiliChannelSeriesIE,
    'bilicolle': BilibiliChannelCollectionsIE,
    'biliseries.new': BilibiliChannelSeriesIENew,
    'bilicolle.new': BilibiliChannelCollectionsIENew,
    'biliepisode': BilibiliEpisodesIE,
    'bilichannel': BilibiliChannelIE,
    'glob': localGlob,
    'biliuserupload': BilibiliUserUploadIE,
}

FILTERS = {
    None: lambda r: [x[1] for x in r],
    'karaoke': lambda r: url_filter(r, or_keywords=['歌', '唱', '黑听', '歌回', '歌台']),
    'moonlight': lambda r: url_filter(r, or_keywords=['歌', '唱', '黑听', '汐汉三']),
    "steria": lambda r: url_filter(r, or_keywords=["歌杂", "歌回", "黑听", "3D歌回", "唱歌", '唱歌+云顶之弈','歌']),
    'nopart': lambda r: url_filter(r, no_keywords=['part',]),
    'nogame': lambda r: url_filter(r, no_keywords=['游戏',]),
    'song_from_stream': lambda r: url_filter(r, or_keywords=['歌切',]),
    'hachi': lambda r: url_filter(r, or_keywords=['月','歌', '唱', '黑听', '歌回', '歌台', '大哥L', '歌势']),
    'no-song-cut': lambda r: url_filter(r, no_keywords=['[歌切]']),
}


def extract_wrapper(url, extractor=EXTRACTORS['biliepisode'](), filter=FILTERS[None]):
    return filter(extractor.extract(url))