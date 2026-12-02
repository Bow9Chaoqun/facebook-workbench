"""Generate realistic English personal profiles (Last Name, First Name, Year, Month, Day, Gender)."""

import argparse
import calendar
from datetime import date
import json
from pathlib import Path
import secrets
import string
import sys

PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = PROGRAM_DIR.parent

LAST_NAMES = (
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
    "Crawford", "Boyd", "Mason", "Morales", "Warren", "Dixon", "Ramos", "Reyes",
    "Burns", "Gordon", "Shaw", "Holmes", "Rice", "Robertson", "Hunt", "Black",
    "Daniels", "Mills", "Nichols", "Grant", "Knight", "Ferguson", "Rose", "Stone",
    "Hawkins", "Dunn", "Perkins", "Hudson", "Spencer", "Gardner", "Stephens", "Payne",
    "Pierce", "Berry", "Matthews", "Arnold", "Wagner", "Willis", "Ray", "Watkins",
)

MALE_FIRST_NAMES = (
    "James", "Michael", "Robert", "John", "David", "William", "Richard", "Joseph",
    "Thomas", "Christopher", "Charles", "Daniel", "Matthew", "Anthony", "Mark", "Donald",
    "Steven", "Andrew", "Paul", "Joshua", "Kenneth", "Kevin", "Brian", "George",
    "Timothy", "Ronald", "Jason", "Edward", "Jeffrey", "Ryan", "Jacob", "Gary",
    "Nicholas", "Eric", "Jonathan", "Stephen", "Larry", "Justin", "Scott", "Brandon",
    "Benjamin", "Samuel", "Gregory", "Alexander", "Patrick", "Frank", "Raymond", "Jack",
    "Dennis", "Jerry", "Tyler", "Aaron", "Henry", "adam", "Nathan", "Zachary",
    "Walter", "Kyle", "Harold", "Carl", "Jeremy", "Keith", "Roger", "Gerald",
    "Ethan", "Arthur", "Terry", "Christian", "Sean", "Lawrence", "Austin", "Noah",
    "Jesse", "Joe", "Bryan", "Billy", "Jordan", "Albert", "Dylan", "Bruce",
    "Willie", "Gabriel", "Logan", "Alan", "Juan", "Wayne", "Elijah", "Randy",
    "Roy", "Vincent", "Ralph", "Eugene", "Russell", "Bobby", "Mason", "Philip",
    "Louis", "Caleb", "Liam", "Owen", "Connor", "Luke", "Isaac", "Evan",
)

FEMALE_FIRST_NAMES = (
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
    "Judy", "Sophia", "Grace", "Denise", "Amber", "Doris", "Marilyn", "Danielle",
    "Beverly", "Isabella", "Theresa", "Diana", "Natalie", "Brittany", "Charlotte", "Marie",
    "Kayla", "Alexis", "Lori", "Chloe", "Claire", "Lily", "Zoe", "Audrey",
)


def generate_birthday(min_age=20, max_age=30):
    """Generate a valid adult birthday with exact age between min_age (20) and max_age (30) years old."""
    today = date.today()
    min_age = max(18, int(min_age))
    max_age = max(min_age, int(max_age))

    while True:
        target_age = secrets.randbelow(max_age - min_age + 1) + min_age
        year = today.year - target_age
        month = secrets.randbelow(12) + 1
        max_day = calendar.monthrange(year, month)[1]
        day = secrets.randbelow(max_day) + 1
        bday = date(year, month, day)
        actual_age = today.year - bday.year - ((today.month, today.day) < (bday.month, bday.day))
        if min_age <= actual_age <= max_age:
            return {
                "年": year,
                "月": month,
                "日": day,
                "年龄": actual_age,
                "出生日期": f"{year:04d}-{month:02d}-{day:02d}",
            }


def generate_password(length=9):
    """Generate a random alphanumeric password (uppercase + lowercase + digits, <= 10 chars)."""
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


def generate_english_profile(*, gender=None, min_age=20, max_age=30, password_length=9):
    """Generate one English profile with Last Name (姓氏), First Name (名字), Year/Month/Day (20-30 yrs old), Gender (性别), and Password (密码 <=10 chars)."""
    normalized_gender = None
    if isinstance(gender, str) and gender.strip():
        g = gender.strip().casefold()
        if g in ("男", "男性", "male", "m"):
            normalized_gender = "男"
        elif g in ("女", "女性", "female", "f"):
            normalized_gender = "女"
    if normalized_gender is None:
        normalized_gender = secrets.choice(("男", "女"))

    first_pool = MALE_FIRST_NAMES if normalized_gender == "男" else FEMALE_FIRST_NAMES
    first_name = secrets.choice(first_pool).capitalize()
    last_name = secrets.choice(LAST_NAMES).capitalize()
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
    }


def fill_row_english_profile(row, *, overwrite=False, unified_password="", auto_password=True):
    """Fill missing (or all if overwrite=True) profile fields in an account row dict."""
    existing_gender = row.get("gender", "") if not overwrite else ""
    generated = generate_english_profile(gender=existing_gender)

    updated = dict(row)
    if overwrite or not str(updated.get("last_name", "")).strip():
        updated["last_name"] = generated["姓氏"]
    if overwrite or not str(updated.get("first_name", "")).strip():
        updated["first_name"] = generated["名字"]
    if overwrite or not str(updated.get("birthday", "")).strip():
        updated["birthday"] = generated["出生日期"]
        updated["year"] = generated["年"]
        updated["month"] = generated["月"]
        updated["day"] = generated["日"]
    if overwrite or not str(updated.get("gender", "")).strip():
        updated["gender"] = generated["性别"]

    if overwrite or not str(updated.get("password", "")).strip():
        if auto_password:
            updated["password"] = generated["密码"]
        elif str(unified_password).strip():
            updated["password"] = str(unified_password).strip()
    return updated, generated


def generate_batch_profiles(count=10, *, min_age=20, max_age=30):
    """Return a list of `count` generated English profiles."""
    return [generate_english_profile(min_age=min_age, max_age=max_age) for _ in range(max(1, count))]


def main():
    parser = argparse.ArgumentParser(description="生成英文注册资料（姓、名、年、月、日、20-30岁、性别、10位内大小写数字密码）。")
    parser.add_argument("--count", type=int, default=5, help="生成条数，默认 5")
    parser.add_argument("--min-age", type=int, default=20, help="最小年龄，默认 20")
    parser.add_argument("--max-age", type=int, default=30, help="最大年龄，默认 30")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    args = parser.parse_args()

    profiles = generate_batch_profiles(args.count, min_age=args.min_age, max_age=args.max_age)
    if args.json:
        print(json.dumps(profiles, ensure_ascii=False, indent=2))
    else:
        for idx, p in enumerate(profiles, 1):
            print(
                f"{idx:02d}. 姓氏(Last): {p['姓氏']} | 名字(First): {p['名字']} | "
                f"年: {p['年']} 月: {p['月']:02d} 日: {p['日']:02d} ({p['出生日期']}, {p['年龄']}岁) | "
                f"性别: {p['性别']} | 密码: {p['密码']}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
