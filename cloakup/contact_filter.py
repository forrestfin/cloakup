"""12-01 3a 设计 5.5：发给候选人的文字里的联系方式检查（确定性规则，只用通用样式，不写任何岗位或行业的词，约束 8）。
全角转半角（NFKC）后再匹配；网址、邮箱、微信号、微博、QQ 号看去掉空白后的文字（“h t t p s://”照样命中），号码只把数字之间的空格、横线去掉；
手机号另把数字之间的点去掉再看一次（12-01 3a 终审 T4：“138.0013.8000”）。
只返回命中类别，调用方不记、不展示号码原文。"""
import re
import unicodedata

CATEGORIES = ('url', 'wechat', 'weibo', 'email', 'phone', 'qq')
LABELS = {'url': '网址', 'wechat': '微信号', 'weibo': '微博账号', 'email': '邮箱', 'phone': '电话号码', 'qq': 'QQ 号'}
EMAIL = re.compile(r'[a-z0-9_.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}')
URL = re.compile(r'https?://|www\.|(?<![a-z0-9@])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|cn|net|org|cc|io|me|top|xyz|info|vip|club|site|link|ly|co)(?![a-z])')
WECHAT = re.compile(r'(?:微信|weixin|wechat|vx|wx|v信|威信|薇信|卫星)(?:号|账号|id)?[:=]?[a-z][a-z0-9_-]{4,19}')
WEIBO = re.compile(r'(?:微博|weibo)(?:号|账号|id)?(?::@?|@)[\w\u4e00-\u9fff]')
QQ = re.compile(r'(?:qq|扣扣)(?:号码|号|账号)?[:=]?\d{5,11}(?!\d)')  # 12-01 3a 终审 T4
MOBILE = re.compile(r'(?<!\d)(?:\+?86)?1[3-9]\d{9}(?!\d)')
PHONE = re.compile(r'(?<!\d)(?:\+?86)?1[3-9]\d{9}(?!\d)|(?<!\d)0\d{2,3}\d{7,8}(?!\d)|(?<!\d)[48]00\d{7}(?!\d)')


def find(text: str) -> list[str]:
    """命中的类别（按 CATEGORIES 顺序），没有命中返回 []。"""
    if not isinstance(text, str) or not text: return []
    plain = unicodedata.normalize('NFKC', text).casefold()
    compact = re.sub(r'\s+', '', plain)
    digits = re.sub(r'(?<=\d)[\s\-—–]+(?=\d)', '', plain)
    dotted = re.sub(r'(?<=\d)[\s.\-—–]+(?=\d)', '', plain)
    rest = EMAIL.sub(' ', compact)
    hits = {'email': bool(EMAIL.search(compact)), 'url': bool(URL.search(rest)), 'wechat': bool(WECHAT.search(rest)),
            'weibo': bool(WEIBO.search(rest)), 'phone': bool(PHONE.search(digits) or MOBILE.search(dotted)), 'qq': bool(QQ.search(rest))}
    return [k for k in CATEGORIES if hits[k]]
