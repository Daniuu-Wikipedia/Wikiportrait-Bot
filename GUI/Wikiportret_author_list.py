"""
Compiles author_categories.json: the authors of Wikiportret files that have their own category on Commons
('Photographs by <name>', 'Images by <name>', ... see WORDINGS).
Used by WebImage.set_author_category to fill in the review form.

Runs every month on Toolforge (job 'authorlist', see Shell_scripts/Run_background.sh). It can also be run by hand, at
any time (a slow but gentle job of up to half an hour, read-only, no login needed):
    python Wikiportret_author_list.py               (updates author_categories.json next to this script)
    python Wikiportret_author_list.py other.json    (writes to another file, e.g. to compare)

How it works:
    1. Read all files on Commons with the Wikiportret template (50 per request), and the author of each file
    2. If the file is already in a category that names the author (see WORDINGS), use that one. For all other authors,
       try their name with each of the WORDINGS: 'Photographs by <name>', 'Images by <name>', ...
    3. Keep the categories that exist and contain files (50 per request). Authors that are in the list are skipped
    4. Add what is new to the file. Lines that are already there (also manual edits) are never changed, and only removed
       if their category does not exist (anymore) or is empty
    5. Remove duplicates: names that only differ in capitals, accents or punctuation (the form ignores those as well)
"""

import json
import os
import re
import sys
import time
import unicodedata

import requests

TEMPLATE = 'Template:Wikiportrait2'
API = 'https://commons.wikimedia.org/w/api.php'
OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'author_categories.json')

# How these categories are named, the most common one first: that one wins if an author has more than one
# Keep in sync with Image.AUTHOR_WORDINGS in Wikiportret_core
# Deliberately not included: 'Images uploaded by' & 'Photographs uploaded by' (that is the volunteer, not the author)
WORDINGS = ('Photographs by', 'Images by', 'Photos by', 'Pictures by')

# Same pattern as Image.author in Wikiportret_core: the lookup only works if both read the author in the same way
AUTHOR = re.compile(r'^[^\S\n]*\|\s*Author[^\S\n]*=[^\S\n]*(\S.*?)[^\S\n]*$', re.MULTILINE | re.IGNORECASE)
CATEGORY = re.compile(rf'\[\[\s*Category:\s*((?:{"|".join(WORDINGS)}) [^]|]+?)\s*[]|]')

# Authors that names_author accepts, but whose category belongs to somebody else
IGNORED = {'© Sylvia Willink, weduwe van de maker Carel Willink'}

session = requests.Session()
session.headers['User-Agent'] = 'author-category-list/1.0'


def query(**params):
    """One API request, at a gentle pace. Waits and tries again if Commons says that we are going too fast"""
    for _ in range(5):
        time.sleep(3)
        response = session.get(API, timeout=30,
                               params={'action': 'query', 'format': 'json', 'formatversion': 2, **params})
        if response.status_code in (429, 503):
            time.sleep(int(response.headers.get('Retry-After', 10)))
            continue
        response.raise_for_status()
        data = response.json()
        if 'error' in data:  # Never go on with half a list
            raise RuntimeError(data['error'])
        return data
    raise RuntimeError('Commons keeps refusing the requests (too busy or rate limit): try again later')


def file_texts():
    """The wikitext of every file on Commons with the Wikiportret template"""
    proceed = {}
    while proceed is not None:
        data = query(generator='embeddedin', geititle=TEMPLATE, geinamespace=6, geilimit=50,
                     prop='revisions', rvprop='content', rvslots='main', **proceed)
        for page in data.get('query', {}).get('pages', []):
            if 'revisions' in page:
                yield page['revisions'][0]['slots']['main'].get('content', '')
        proceed = data.get('continue')


def read_author(text):
    """The name of the author on a file page, without links to (other) wikis and websites. Same as Image.author"""
    match = AUTHOR.search(text)
    if match is None:
        return None
    name = re.sub(r'\[\[(?:[^]|]*\|)?([^]|]*)]]', r'\1', match.group(1))
    return re.sub(r'\[?https?://\S+', '', name).strip(' ,/[]') or None


def simplify(text):
    """Lower case, without accents and punctuation: to compare names (also used by WebImage.set_author_category)"""
    letters = ''.join(c for c in unicodedata.normalize('NFKD', text.casefold()) if not unicodedata.combining(c))
    return ' '.join(re.findall(r'\w+', letters))


def names_author(category, author):
    """
    True if the category is about this author: the last word of the name in the category (the surname) is in the author
    field. Something between brackets at the end, e.g. '(Wikiportrait uploads)', is no part of the name
    """
    words = simplify(re.sub(r'\(.*\)$', '', category)).split()
    return bool(words) and words[-1] in simplify(author)


def possible_categories(author, text):
    """The categories that this author may have, best one first: the one on the file page, or else all WORDINGS"""
    on_page = [category for category in CATEGORY.findall(text) if names_author(category, author)]
    if on_page:
        return on_page
    if len(author) > 80 or re.search(r'[#<>{}|[\]]', author):  # A whole story or a template: never a page title
        return []
    return [f'{wording} {author}' for wording in WORDINGS]


def with_files(categories):
    """Those of the categories that contain files and have a page on Commons (so no red links)"""
    categories, found = sorted(categories), set()
    for i in range(0, len(categories), 50):
        data = query(prop='categoryinfo', titles='|'.join(f'Category:{name}' for name in categories[i:i + 50]))
        found |= {page['title'].removeprefix('Category:') for page in data['query']['pages']
                  if page.get('categoryinfo', {}).get('files') and not page.get('missing')}
    return found


def without_duplicates(authors):
    """One entry per name (see simplify), preferably spelled like the category. The first category wins"""
    unique = {}  # {simplified name: (author, category)}
    for author, category in authors.items():
        first = unique.setdefault(simplify(author), (author, category))
        if first[1] == category and category.endswith(f' {author}'):
            unique[simplify(author)] = (author, category)
    return dict(unique.values())


def compile_list(known):
    """{author: category} for all authors with an existing category. Known authors keep theirs, if it still exists"""
    options, files = {author: [category] for author, category in known.items()}, 0  # {author: [possible categories]}
    for text in file_texts():
        files += 1
        author = read_author(text)
        if author and author not in known and author not in IGNORED:
            categories = possible_categories(author, text)
            # A category on one of the files (short list) is better than only trying the name
            if author not in options or len(categories) < len(options[author]):
                options[author] = categories
    print(f'{files} files read, checking the categories of {len(options)} authors', flush=True)
    existing = with_files({category for categories in options.values() for category in categories})
    found = {author: next((c for c in categories if c in existing), None) for author, categories in options.items()}
    return without_duplicates({author: category for author, category in found.items() if category})


if __name__ == '__main__':
    path = sys.argv[1] if len(sys.argv) > 1 else OUTPUT
    known = {}
    if os.path.exists(path):
        with open(path, encoding='utf8') as f:
            known = json.load(f)
    result = compile_list(known)
    for name in sorted(result.keys() - known.keys()):
        print(f'New: {name} -> {result[name]}')
    for name in sorted(known.keys() - result.keys()):
        print(f'Removed (duplicate, or no existing category): {name} -> {known[name]}')
    with open(path + '.tmp', 'w', encoding='utf8') as f:
        json.dump(dict(sorted(result.items(), key=lambda item: (item[1].casefold(), item[0].casefold()))), f,
                  ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(path + '.tmp', path)  # In one go: the background job never sees a half written file
    print(f'{len(result)} authors, {len(set(result.values()))} categories in {path}')
