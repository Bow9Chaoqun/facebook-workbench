"""Location-adaptive and IP-aware name and persona generator for Facebook registration.

Supports dynamic generation of natural Last Name, First Name, Gender, Birthday (20-30yo),
and password based on the detected exit IP country/region (US, TW, HK, MY, SG, JP, KR, DE, FR, ES, PH, etc.).
"""

import calendar
from datetime import date
import re
import secrets
import string

# -------------------------------------------------------------
# 1. 欧美国家 (US, UK, CA, AU, NZ, IE, etc.)
# -------------------------------------------------------------
US_LAST_NAMES = (
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Miller", "Davis", "Wilson",
    "Anderson", "Taylor", "Thomas", "Moore", "Jackson", "Martin", "Lee", "Thompson",
    "White", "Harris", "Clark", "Lewis", "Robinson", "Walker", "Young", "Allen",
    "King", "Wright", "Scott", "Hill", "Green", "Adams", "Baker", "Nelson",
    "Hall", "Campbell", "Mitchell", "Carter", "Roberts", "Phillips", "Evans", "Turner",
    "Parker", "Collins", "Edwards", "Stewart", "Morris", "Murphy", "Cook", "Rogers",
    "Morgan", "Peterson", "Cooper", "Reed", "Bailey", "Bell", "Howard", "Ward",
    "Cox", "Richardson", "Wood", "Watson", "Brooks", "Bennett", "Gray", "James",
    "Hughes", "Price", "Myers", "Long", "Foster", "Sanders", "Ross", "Powell",
    "Jenkins", "Perry", "Russell", "Sullivan", "Coleman", "Butler", "Henderson", "Barnes",
    "Fisher", "Simmons", "Jordan", "Patterson", "Alexander", "Hamilton", "Graham", "Reynolds",
    "Griffin", "Wallace", "West", "Cole", "Hayes", "Bryant", "Gibson", "Ellis",
    "Stevens", "Murray", "Ford", "Marshall", "Owens", "Harrison", "Woods", "Kennedy",
    "Wells", "Henry", "Freeman", "Webb", "Tucker", "Palmer", "Hunter", "Hicks",
)

US_MALE_FIRST = (
    "James", "Michael", "Robert", "John", "David", "William", "Richard", "Joseph",
    "Thomas", "Christopher", "Charles", "Daniel", "Matthew", "Anthony", "Mark", "Donald",
    "Steven", "Andrew", "Paul", "Joshua", "Kenneth", "Kevin", "Brian", "George",
    "Timothy", "Ronald", "Jason", "Edward", "Jeffrey", "Ryan", "Jacob", "Gary",
    "Nicholas", "Eric", "Jonathan", "Stephen", "Larry", "Justin", "Scott", "Brandon",
    "Benjamin", "Samuel", "Gregory", "Alexander", "Patrick", "Frank", "Raymond", "Jack",
    "Dennis", "Jerry", "Tyler", "Aaron", "Henry", "Adam", "Nathan", "Zachary",
    "Walter", "Kyle", "Harold", "Carl", "Jeremy", "Keith", "Roger", "Gerald",
    "Ethan", "Arthur", "Terry", "Christian", "Sean", "Lawrence", "Austin", "Noah",
    "Jesse", "Joe", "Bryan", "Billy", "Jordan", "Albert", "Dylan", "Bruce",
)

US_FEMALE_FIRST = (
    "Mary", "Patricia", "Jennifer", "Linda", "Elizabeth", "Barbara", "Susan", "Jessica",
    "Sarah", "Karen", "Lisa", "Nancy", "Betty", "Margaret", "Sandra", "Ashley",
    "Kimberly", "Emily", "Donna", "Michelle", "Carol", "Amanda", "Melissa", "Deborah",
    "Stephanie", "Rebecca", "Sharon", "Laura", "Cynthia", "Kathleen", "Amy", "Angela",
    "Shirley", "Anna", "Brenda", "Pamela", "Emma", "Nicole", "Helen", "Samantha",
    "Katherine", "Christine", "Debra", "Rachel", "Carolyn", "Janet", "Catherine", "Maria",
    "Heather", "Diane", "Ruth", "Julie", "Olivia", "Joyce", "Virginia", "Victoria",
    "Kelly", "Lauren", "Christina", "Joan", "Evelyn", "Judith", "Megan", "Andrea",
    "Cheryl", "Hannah", "Jacqueline", "Martha", "Gloria", "Teresa", "Ann", "Sara",
    "Madison", "Frances", "Kathryn", "Janice", "Jean", "Abigail", "Alice", "Julia",
)

# -------------------------------------------------------------
# 2. 中国台湾 (TW) & 中国香港 (HK)
# -------------------------------------------------------------
TW_LAST_NAMES_ZH = (
    "陳", "林", "黃", "張", "李", "王", "吳", "劉", "蔡", "楊",
    "許", "鄭", "謝", "洪", "郭", "邱", "曾", "廖", "賴", "徐",
    "周", "葉", "蘇", "莊", "江", "呂", "何", "羅", "高", "蕭",
    "潘", "朱", "簡", "彭", "游", "詹", "胡", "施", "沈", "余",
    "盧", "梁", "趙", "顏", "柯", "翁", "魏", "孫", "戴", "范",
)

TW_MALE_FIRST_ZH = (
    "偉銘", "家豪", "冠宇", "柏翰", "俊傑", "宗憲", "宇軒", "承恩", "冠廷", "志偉",
    "建宏", "彥廷", "信宏", "博凱", "子軒", "奕廷", "正雄", "文彬", "哲銘", "凱文",
    "柏宇", "翔宇", "俊宏", "冠霖", "冠勳", "智凱", "宇翔", "家瑋", "明輝", "浩然",
    "致遠", "宏偉", "俊賢", "立揚", "品睿", "宸睿", "廷宇", "恩碩", "宥廷", "柏叡",
)

TW_FEMALE_FIRST_ZH = (
    "雅婷", "怡君", "婷婷", "冠伶", "鈺婷", "詩涵", "淑芬", "美玲", "雅惠", "美惠",
    "佩君", "怡婷", "佳穎", "心怡", "惠雯", "欣儀", "依婷", "雅雯", "靜怡", "慧玲",
    "佳蓉", "欣妤", "宛真", "詩婷", "玉芬", "雅芳", "麗華", "文萱", "佩珊", "婉婷",
    "芷晴", "子涵", "品妍", "芸瑄", "語彤", "晴萱", "宜蓁", "郁婷", "思妤", "若涵",
)

TW_LAST_NAMES_EN = (
    "Chen", "Lin", "Huang", "Chang", "Lee", "Wang", "Wu", "Liu", "Tsai", "Yang",
    "Hsu", "Cheng", "Hsieh", "Hung", "Kuo", "Chiu", "Tseng", "Liao", "Lai", "Chou",
    "Yeh", "Su", "Chuang", "Chiang", "Lu", "Ho", "Lo", "Kao", "Hsiao", "Pan",
)

TW_MALE_FIRST_EN = (
    "Wei-Ming", "Chia-Hao", "Kuan-Yu", "Po-Han", "Chun-Chieh", "Tsung-Hsien", "Yu-Hsuan",
    "Cheng-En", "Kuan-Ting", "Chih-Wei", "Chien-Hung", "Yen-Ting", "Hsin-Hung", "Po-Kai",
    "Tzu-Hsuan", "Yi-Ting", "Kevin", "Jason", "Eric", "Brian", "Alex", "David", "Ryan",
)

TW_FEMALE_FIRST_EN = (
    "Ya-Ting", "Yi-Chun", "Ting-Ting", "Kuan-Ling", "Yu-Ting", "Shih-Han", "Shu-Fen",
    "Mei-Ling", "Ya-Hui", "Mei-Hui", "Pei-Chun", "Yi-Ting", "Chia-Ying", "Hsin-Yi",
    "Emily", "Jessica", "Tiffany", "Angela", "Amy", "Grace", "Joyce", "Vicky", "Peggy",
)

# -------------------------------------------------------------
# 3. 马来西亚 (MY) & 新加坡 (SG)
# -------------------------------------------------------------
MY_LAST_NAMES = (
    "Tan", "Lim", "Lee", "Ng", "Wong", "Goh", "Teoh", "Chong", "Yap", "Chan",
    "Low", "Khoo", "Ong", "Koh", "Sim", "Tay", "Chia", "Chew", "Cheah", "Liew",
    "Foo", "Ooi", "Seah", "Phang", "Beh", "Tee", "Chua", "Pua", "Khor", "Lau",
    "Leong", "Chin", "Kwan", "Yong", "Soo", "Chow", "Siow", "Ang", "Ho", "Pang",
)

MY_MALE_FIRST = (
    "Wei Keong", "Jun Jie", "Wei Lun", "Zhi Wei", "Jian Hao", "Kok Keong", "Kah Wai",
    "Ming Xuan", "Chun Kit", "Wai Leong", "Chee Keong", "Zi Yang", "Boon Kiat", "Seng Huat",
    "Kelvin", "Lucas", "Bryan", "Jason", "Ryan", "Marcus", "Alvin", "Daniel", "Derrick",
    "Wilson", "Darren", "Kenny", "Aaron", "Justin", "Brandon", "Ivan", "Jacky", "Adrian",
)

MY_FEMALE_FIRST = (
    "Mei Ling", "Xin Yi", "Jia Ying", "Hui Shan", "Shu Ting", "Pei Shan", "Hui Xin",
    "Zhi Ying", "Li Ping", "Yen Nee", "Sook Fun", "Poh Yee", "Yee Ling", "Boon Hui",
    "Michelle", "Kelly", "Janice", "Rachel", "Nicole", "Amanda", "Chloe", "Joyce",
    "Grace", "Emily", "Crystal", "Jessica", "Tiffany", "Samantha", "Joanne", "Shirley",
)

# -------------------------------------------------------------
# 4. 日本 (JP)
# -------------------------------------------------------------
JP_LAST_NAMES = (
    "Sato", "Suzuki", "Takahashi", "Tanaka", "Watanabe", "Ito", "Yamamoto", "Nakamura",
    "Kobayashi", "Kato", "Yoshida", "Yamada", "Sasaki", "Yamaguchi", "Saito", "Matsumoto",
    "Inoue", "Kimura", "Hayashi", "Shimizu", "Yamazaki", "Mori", "Abe", "Ikeda", "Hashimoto",
    "Yamashita", "Ishikawa", "Nakajima", "Maeda", "Fujita", "Ogawa", "Goto", "Okada", "Hasegawa",
)

JP_MALE_FIRST = (
    "Kenji", "Daiki", "Ren", "Hiroshi", "Takumi", "Kento", "Shota", "Souta", "Yuto", "Kazuki",
    "Haruto", "Riku", "Yuuki", "Tatsuya", "Ryota", "Naoki", "Koki", "Hayato", "Kaito", "Shinji",
    "Ryosuke", "Kazuya", "Yuuto", "Taichi", "Yuuma", "Daisuke", "Shohei", "Kota", "Masato",
)

JP_FEMALE_FIRST = (
    "Yui", "Aoi", "Hina", "Sakura", "Rin", "Mio", "Nanami", "Riko", "Akari", "Misaki",
    "Mayu", "Ayaka", "Kana", "Haruka", "Yuka", "Rina", "Nana", "Honoka", "Asuka", "Mai",
    "Rio", "Hiyori", "Koharu", "Yuna", "Miku", "Saki", "Ayane", "Hinata", "Suzu", "Mei",
)

# -------------------------------------------------------------
# 5. 韩国 (KR)
# -------------------------------------------------------------
KR_LAST_NAMES = (
    "Kim", "Lee", "Park", "Choi", "Jeong", "Kang", "Cho", "Yoon", "Jang", "Lim",
    "Han", "Oh", "Seo", "Shin", "Kwon", "Hwang", "Ahn", "Song", "Ryu", "Hong",
    "Ko", "Moon", "Yang", "Son", "Bae", "Baek", "Heo", "Yoo", "Nam", "Sim",
)

KR_MALE_FIRST = (
    "Min-jun", "Seo-jun", "Do-yun", "Ye-jun", "Si-woo", "Ha-joon", "Ju-won", "Ji-ho",
    "Joon-woo", "Hyun-woo", "Gun-woo", "Woo-jin", "Sung-min", "Dong-hyun", "Min-soo",
    "Jin-woo", "Tae-hyung", "Jae-hyun", "Seung-woo", "Jun-seo", "Ji-hoon", "Sung-hoon",
)

KR_FEMALE_FIRST = (
    "Seo-yeon", "Seo-yun", "Ji-woo", "Seo-hyeon", "Min-seo", "Ha-eun", "Ha-yoon", "Yoon-seo",
    "Ji-min", "Chae-won", "Soo-bin", "Da-eun", "Ye-eun", "Eun-ji", "Hye-jin", "Ji-yoon",
    "Yu-na", "Su-jin", "Ji-eun", "So-yeon", "Chae-young", "Na-yeon", "Min-ji", "Ye-jin",
)

# -------------------------------------------------------------
# 6. 欧洲主要国家 (DE 德国, FR 法国, ES 西班牙/拉美)
# -------------------------------------------------------------
DE_LAST_NAMES = ("Muller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer", "Wagner", "Becker", "Schulz", "Hoffmann")
DE_MALE_FIRST = ("Lukas", "Maximilian", "Jakob", "Felix", "Jonas", "Leon", "Paul", "Finn", "Elias", "Ben")
DE_FEMALE_FIRST = ("Emma", "Mia", "Hannah", "Sophia", "Emilia", "Lina", "Marie", "Mila", "Lea", "Ella")

FR_LAST_NAMES = ("Martin", "Bernard", "Dubois", "Thomas", "Robert", "Richard", "Petit", "Durand", "Leroy", "Moreau")
FR_MALE_FIRST = ("Gabriel", "Leo", "Raphael", "Arthur", "Louis", "Lucas", "Adam", "Jules", "Hugo", "Mael")
FR_FEMALE_FIRST = ("Jade", "Louise", "Ambre", "Alice", "Rose", "Anna", "Emma", "Romy", "Chloe", "Ines")

ES_LAST_NAMES = ("Garcia", "Rodriguez", "Gonzalez", "Fernandez", "Lopez", "Martinez", "Sanchez", "Perez", "Gomez", "Martin")
ES_MALE_FIRST = ("Mateo", "Santiago", "Lucas", "Alejandro", "Daniel", "Diego", "Manuel", "David", "Nicolas", "Martin")
ES_FEMALE_FIRST = ("Sofia", "Isabella", "Valentina", "Camila", "Valeria", "Mariana", "Lucia", "Elena", "Victoria", "Martina")


def normalize_region(country_or_location="", country_code=""):
    """Identify regional cultural category from country string or ISO code."""
    text = f"{country_or_location or ''} {country_code or ''}".casefold()

    if any(k in text for k in ("taiwan", "台湾", "tw", "台北", "高雄", "台中")):
        return "TW"
    if any(k in text for k in ("hong kong", "香港", "hk")):
        return "HK"
    if any(k in text for k in ("malaysia", "马来西亚", "my", "kuala lumpur", "吉隆坡", "柔佛", "槟城")):
        return "MY"
    if any(k in text for k in ("singapore", "新加坡", "sg")):
        return "SG"
    if any(k in text for k in ("japan", "日本", "jp", "tokyo", "osaka", "东京", "大阪")):
        return "JP"
    if any(k in text for k in ("korea", "韩国", "kr", "seoul", "首尔")):
        return "KR"
    if any(k in text for k in ("germany", "德国", "de", "deutschland")):
        return "DE"
    if any(k in text for k in ("france", "法国", "fr")):
        return "FR"
    if any(k in text for k in ("spain", "西班牙", "es", "mexico", "墨西哥", "mx")):
        return "ES"
    if any(k in text for k in ("philippines", "菲律宾", "ph")):
        return "PH"
    # Default to Western / English
    return "US"


def generate_birthday(min_age=20, max_age=30):
    """Generate realistic birthday between min_age and max_age."""
    today = date.today()
    min_age = max(18, int(min_age))
    max_age = max(min_age, int(max_age))

    target_age = secrets.randbelow(max_age - min_age + 1) + min_age
    year = today.year - target_age
    month = secrets.randbelow(12) + 1
    max_day = calendar.monthrange(year, month)[1]
    day = secrets.randbelow(max_day) + 1
    bday = date(year, month, day)

    return {
        "年": str(year),
        "月": f"{month:02d}",
        "日": f"{day:02d}",
        "年龄": target_age,
        "出生日期": f"{year:04d}-{month:02d}-{day:02d}",
    }


def generate_password(length=9):
    """Generate secure password <= 10 characters."""
    length = max(8, min(int(length), 10))
    uppers = string.ascii_uppercase
    lowers = string.ascii_lowercase
    digits = string.digits
    chars = [
        secrets.choice(uppers),
        secrets.choice(uppers),
        secrets.choice(lowers),
        secrets.choice(lowers),
        secrets.choice(digits),
        secrets.choice(digits),
    ]
    all_pool = uppers + lowers + digits
    while len(chars) < length:
        chars.append(secrets.choice(all_pool))
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def generate_adaptive_profile(
    *,
    country_or_location="",
    country_code="",
    gender=None,
    min_age=20,
    max_age=30,
    password_length=9,
):
    """Generate a persona profile that naturally matches the detected IP location/culture."""
    region = normalize_region(country_or_location, country_code)

    normalized_gender = None
    if isinstance(gender, str) and gender.strip():
        g = gender.strip().casefold()
        if g in ("男", "男性", "male", "m"):
            normalized_gender = "男"
        elif g in ("女", "女性", "female", "f"):
            normalized_gender = "女"
    if normalized_gender is None:
        normalized_gender = secrets.choice(("男", "女"))

    is_male = normalized_gender == "男"

    if region in ("TW", "HK"):
        # 60% chance Traditional Chinese, 40% chance Taiwan/HK Romanized English
        use_chinese_chars = secrets.randbelow(10) < 6
        if use_chinese_chars:
            last_name = secrets.choice(TW_LAST_NAMES_ZH)
            first_name = secrets.choice(TW_MALE_FIRST_ZH if is_male else TW_FEMALE_FIRST_ZH)
            matched_region = "台湾/香港 (繁体中文)"
        else:
            last_name = secrets.choice(TW_LAST_NAMES_EN)
            first_name = secrets.choice(TW_MALE_FIRST_EN if is_male else TW_FEMALE_FIRST_EN)
            matched_region = "台湾/香港 (通用英文)"

    elif region in ("MY", "SG"):
        last_name = secrets.choice(MY_LAST_NAMES)
        first_name = secrets.choice(MY_MALE_FIRST if is_male else MY_FEMALE_FIRST)
        matched_region = "马来西亚/新加坡"

    elif region == "JP":
        last_name = secrets.choice(JP_LAST_NAMES)
        first_name = secrets.choice(JP_MALE_FIRST if is_male else JP_FEMALE_FIRST)
        matched_region = "日本 (罗马音)"

    elif region == "KR":
        last_name = secrets.choice(KR_LAST_NAMES)
        first_name = secrets.choice(KR_MALE_FIRST if is_male else KR_FEMALE_FIRST)
        matched_region = "韩国 (罗马拼音)"

    elif region == "DE":
        last_name = secrets.choice(DE_LAST_NAMES)
        first_name = secrets.choice(DE_MALE_FIRST if is_male else DE_FEMALE_FIRST)
        matched_region = "德国"

    elif region == "FR":
        last_name = secrets.choice(FR_LAST_NAMES)
        first_name = secrets.choice(FR_MALE_FIRST if is_male else FR_FEMALE_FIRST)
        matched_region = "法国"

    elif region in ("ES", "PH"):
        last_name = secrets.choice(ES_LAST_NAMES)
        first_name = secrets.choice(ES_MALE_FIRST if is_male else ES_FEMALE_FIRST)
        matched_region = "西班牙/拉丁美洲/菲律宾"

    else:
        last_name = secrets.choice(US_LAST_NAMES)
        first_name = secrets.choice(US_MALE_FIRST if is_male else US_FEMALE_FIRST)
        matched_region = "欧美/通用英文"

    bday = generate_birthday(min_age=min_age, max_age=max_age)
    password = generate_password(length=password_length)

    return {
        "姓氏": last_name,
        "名字": first_name,
        "年": bday["年"],
        "月": bday["月"],
        "日": bday["日"],
        "年龄": bday["年龄"],
        "出生日期": bday["出生日期"],
        "性别": normalized_gender,
        "密码": password,
        "地区特征": matched_region,
        "region_code": region,
    }


def get_browser_context_params(country_or_location="", country_code="", detected_timezone=""):
    """
    Return matching browser locale, timezone_id, and regional label for Playwright context
    so that navigator.language, navigator.languages, Accept-Language, and Intl timezone align with the exit IP.
    """
    region = normalize_region(country_or_location, country_code)

    REGION_BROWSER_MAP = {
        "US": {"locale": "en-US", "tz": "America/New_York", "name": "美国 (en-US)"},
        "TW": {"locale": "zh-TW", "tz": "Asia/Taipei", "name": "中国台湾 (zh-TW)"},
        "HK": {"locale": "zh-HK", "tz": "Asia/Hong_Kong", "name": "中国香港 (zh-HK)"},
        "MY": {"locale": "en-MY", "tz": "Asia/Kuala_Lumpur", "name": "马来西亚 (en-MY)"},
        "SG": {"locale": "en-SG", "tz": "Asia/Singapore", "name": "新加坡 (en-SG)"},
        "JP": {"locale": "ja-JP", "tz": "Asia/Tokyo", "name": "日本 (ja-JP)"},
        "KR": {"locale": "ko-KR", "tz": "Asia/Seoul", "name": "韩国 (ko-KR)"},
        "DE": {"locale": "de-DE", "tz": "Europe/Berlin", "name": "德国 (de-DE)"},
        "FR": {"locale": "fr-FR", "tz": "Europe/Paris", "name": "法国 (fr-FR)"},
        "ES": {"locale": "es-ES", "tz": "Europe/Madrid", "name": "西班牙 (es-ES)"},
        "PH": {"locale": "en-PH", "tz": "Asia/Manila", "name": "菲律宾 (en-PH)"},
    }

    conf = REGION_BROWSER_MAP.get(region, {"locale": "en-US", "tz": "America/New_York", "name": "国际通用 (en-US)"})
    # If the IP API detected a real IANA timezone (like America/Los_Angeles), prioritize it
    tz = detected_timezone if (detected_timezone and "/" in detected_timezone) else conf["tz"]

    return {
        "locale": conf["locale"],
        "timezone_id": tz,
        "region_code": region,
        "region_label": conf["name"],
    }


if __name__ == "__main__":
    for test_loc in ("美国 洛杉矶", "台湾 台北市", "马来西亚 吉隆坡", "日本 东京", "韩国 首尔", "德国 柏林"):
        prof = generate_adaptive_profile(country_or_location=test_loc)
        params = get_browser_context_params(country_or_location=test_loc)
        print(f"[{test_loc:<10}] 匹配: {prof['地区特征']:<14} | 浏览器: {params['locale']} / {params['timezone_id']} | 姓名: {prof['姓氏']} {prof['名字']}")
