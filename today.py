import datetime
import hashlib
import json
import os
import time
from zoneinfo import ZoneInfo

from dateutil import relativedelta
from lxml import etree
import requests

# Fine-grained personal access token with All Repositories access:
# Account permissions: read:Followers, read:Starring, read:Watching
# Repository permissions: read:Commit statuses, read:Contents, read:Metadata
HEADERS = {}
USER_NAME = os.environ.get('USER_NAME', 'MatthewRiley05')
REQUEST_TIMEOUT = 30
QUERY_COUNT = {
    'user_getter': 0,
    'follower_getter': 0,
    'graph_repos_stars': 0,
    'recursive_loc': 0,
    'loc_query': 0,
}


def init_headers():
    """Initializes GitHub API authorization headers from ACCESS_TOKEN."""
    global HEADERS
    HEADERS = {'authorization': 'token ' + os.environ['ACCESS_TOKEN']}


def daily_readme(birthday):
    """
    Returns the length of time since the given birthday in Asia/Hong_Kong time,
    e.g. 'XX years, XX months, XX days'.
    """
    today = datetime.datetime.now(ZoneInfo('Asia/Hong_Kong')).date()
    born = birthday.date() if isinstance(birthday, datetime.datetime) else birthday
    diff = relativedelta.relativedelta(today, born)
    return '{} {}, {} {}, {} {}{}'.format(
        diff.years, 'year' + format_plural(diff.years),
        diff.months, 'month' + format_plural(diff.months),
        diff.days, 'day' + format_plural(diff.days),
        ' 🎂' if (diff.months == 0 and diff.days == 0) else '',
    )


def format_plural(unit):
    """Returns 's' when unit != 1, otherwise ''."""
    return 's' if unit != 1 else ''


def simple_request(func_name, query, variables):
    """
    Executes a GraphQL request and returns the parsed JSON response.
    Raises an Exception on non-200 HTTP status or GraphQL errors.
    """
    response = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code != 200:
        raise Exception(func_name, 'has failed with status', response.status_code, response.text, QUERY_COUNT)
    payload = response.json()
    if payload.get('data') is None:
        raise Exception(func_name, 'returned GraphQL errors', payload.get('errors'), QUERY_COUNT)
    if 'errors' in payload:
        print(f"Warning: {func_name} returned partial GraphQL errors: {payload['errors']}")
    return payload


def valid_edges(edges):
    """
    Drops null edges and edges whose node is null.
    GitHub returns these for deleted or inaccessible repositories.
    """
    return [e for e in (edges or []) if e is not None and e.get('node') is not None]


def graph_repos_stars(count_type, owner_affiliation):
    """
    Uses GitHub's GraphQL v4 API to return total repository or star count,
    paginating across all repositories.
    """
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation) {
                totalCount
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            stargazers {
                                totalCount
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    cursor = None
    total_stars = 0
    while True:
        query_count('graph_repos_stars')
        variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
        payload = simple_request(graph_repos_stars.__name__, query, variables)
        repos = payload['data']['user']['repositories']
        if count_type == 'repos':
            return repos['totalCount']
        total_stars += stars_counter(valid_edges(repos['edges']))
        page_info = repos['pageInfo']
        if not page_info['hasNextPage']:
            return total_stars
        cursor = page_info['endCursor']


def recursive_loc(owner, repo_name, owner_id, cache_path, cache_data):
    """
    Uses GitHub's GraphQL v4 API and cursor pagination to fetch 100 commits at a time
    for a repository and returns (addition_total, deletion_total, my_commits).
    """
    query = '''
    query ($repo_name: String!, $owner: String!, $cursor: String) {
        repository(name: $repo_name, owner: $owner) {
            defaultBranchRef {
                target {
                    ... on Commit {
                        history(first: 100, after: $cursor) {
                            totalCount
                            edges {
                                node {
                                    ... on Commit {
                                        committedDate
                                    }
                                    author {
                                        user {
                                            id
                                        }
                                    }
                                    deletions
                                    additions
                                }
                            }
                            pageInfo {
                                endCursor
                                hasNextPage
                            }
                        }
                    }
                }
            }
        }
    }'''
    addition_total = 0
    deletion_total = 0
    my_commits = 0
    cursor = None

    while True:
        query_count('recursive_loc')
        variables = {'repo_name': repo_name, 'owner': owner, 'cursor': cursor}
        response = requests.post(
            'https://api.github.com/graphql',
            json={'query': query, 'variables': variables},
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code != 200:
            save_cache(cache_path, cache_data)
            if response.status_code == 403:
                raise Exception('Too many requests in a short amount of time! Hit GitHub anti-abuse limit.')
            raise Exception('recursive_loc() has failed with status', response.status_code, response.text, QUERY_COUNT)

        payload = response.json()
        if payload.get('data') is None:
            save_cache(cache_path, cache_data)
            raise Exception('recursive_loc() returned GraphQL errors', payload.get('errors'), QUERY_COUNT)
        if 'errors' in payload:
            print(f"Warning: recursive_loc() returned partial GraphQL errors: {payload['errors']}")

        repo_obj = payload['data'].get('repository')
        branch_ref = repo_obj.get('defaultBranchRef') if repo_obj else None
        if branch_ref is None:
            return 0, 0, 0

        history = branch_ref['target']['history']
        for edge in valid_edges(history['edges']):
            node = edge['node']
            author = node.get('author') or {}
            if (author.get('user') or {}).get('id') == owner_id:
                my_commits += 1
                addition_total += node['additions']
                deletion_total += node['deletions']

        if not history['edges'] or not history['pageInfo']['hasNextPage']:
            return addition_total, deletion_total, my_commits
        cursor = history['pageInfo']['endCursor']


def loc_query(owner_affiliation, owner_id, force_cache=False):
    """
    Queries all accessible repositories via GitHub's GraphQL v4 API (60 per page)
    and returns [loc_add, loc_del, loc_net, total_commits, cached].
    """
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            defaultBranchRef {
                                target {
                                    ... on Commit {
                                        history {
                                            totalCount
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    edges = []
    cursor = None
    while True:
        query_count('loc_query')
        variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
        payload = simple_request(loc_query.__name__, query, variables)
        repositories = payload['data']['user']['repositories']
        edges.extend(valid_edges(repositories['edges']))
        page_info = repositories['pageInfo']
        if not page_info['hasNextPage']:
            break
        cursor = page_info['endCursor']

    return cache_builder(edges, owner_id, force_cache)


def cache_paths():
    """Returns (json_cache_path, legacy_txt_cache_path) for the current user."""
    digest = hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest()
    return f'cache/{digest}.json', f'cache/{digest}.txt'


def load_cache(json_path, legacy_path):
    """
    Loads the JSON cache keyed by repo_hash, migrating from the legacy
    text cache if the JSON file does not exist yet.
    """
    if os.path.exists(json_path):
        with open(json_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    repos = {}
    if os.path.exists(legacy_path):
        with open(legacy_path, 'r', encoding='utf-8') as f:
            for line in f:
                parts = line.split()
                if len(parts) == 5 and len(parts[0]) == 64:
                    repo_hash, total_commits, my_commits, additions, deletions = parts
                    repos[repo_hash] = {
                        'total_commits': int(total_commits),
                        'my_commits': int(my_commits),
                        'additions': int(additions),
                        'deletions': int(deletions),
                    }
    return {'repos': repos}


def save_cache(json_path, cache_data):
    """Persists the JSON cache to disk."""
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(cache_data, f, indent=2, sort_keys=True)
        f.write('\n')


def cache_builder(edges, owner_id, force_cache=False):
    """
    Incrementally updates per-repository LOC and commit counts keyed by repo hash.
    Adding or removing a repository only queries the changed repository.
    """
    json_path, legacy_path = cache_paths()
    cache_data = {'repos': {}} if force_cache else load_cache(json_path, legacy_path)
    old_repos = cache_data.get('repos', {})
    new_repos = {}
    all_cached = True

    for edge in valid_edges(edges):
        node = edge['node']
        name_with_owner = node['nameWithOwner']
        repo_hash = hashlib.sha256(name_with_owner.encode('utf-8')).hexdigest()
        branch_ref = node.get('defaultBranchRef')
        current_commits = branch_ref['target']['history']['totalCount'] if branch_ref else 0

        existing = old_repos.get(repo_hash)
        if existing is not None and existing.get('total_commits') == current_commits:
            new_repos[repo_hash] = existing
        else:
            all_cached = False
            if current_commits == 0:
                additions, deletions, my_commits = 0, 0, 0
            else:
                owner, repo_name = name_with_owner.split('/', 1)
                additions, deletions, my_commits = recursive_loc(
                    owner, repo_name, owner_id, json_path, {'repos': {**old_repos, **new_repos}},
                )
            new_repos[repo_hash] = {
                'total_commits': current_commits,
                'my_commits': my_commits,
                'additions': additions,
                'deletions': deletions,
            }

    cache_data = {'repos': new_repos}
    save_cache(json_path, cache_data)

    loc_add = sum(r['additions'] for r in new_repos.values())
    loc_del = sum(r['deletions'] for r in new_repos.values())
    total_my_commits = sum(r['my_commits'] for r in new_repos.values())
    return [loc_add, loc_del, loc_add - loc_del, total_my_commits, all_cached]


def stars_counter(data):
    """Counts total stars in the given repository edges."""
    return sum(edge['node']['stargazers']['totalCount'] for edge in valid_edges(data))


def public_star_count():
    """
    Counts stars on public owned repos via the REST API.
    Used as a fallback when the GraphQL count comes back as zero.
    """
    total, page = 0, 1
    while True:
        response = requests.get(
            f'https://api.github.com/users/{USER_NAME}/repos',
            params={'per_page': 100, 'page': page, 'type': 'owner'},
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code != 200:
            return total
        repos = response.json()
        if not repos:
            return total
        total += sum(repo.get('stargazers_count', 0) for repo in repos)
        if len(repos) < 100:
            return total
        page += 1


def get_stars():
    """
    Returns stars received on owned repositories, using the GraphQL count
    with a public REST fallback.
    """
    stars = graph_repos_stars('stars', ['OWNER'])
    return stars if stars else public_star_count()


def svg_overwrite(filename, age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data):
    """
    Parses an SVG file and updates dynamic stat elements and dot padding
    so every right-column line stays aligned at 60 characters.
    """
    tree = etree.parse(filename)
    root = tree.getroot()

    loc_add_str = f'{loc_data[0]:,}' if isinstance(loc_data[0], int) else str(loc_data[0])
    loc_del_str = f'{loc_data[1]:,}' if isinstance(loc_data[1], int) else str(loc_data[1])
    loc_net_str = f'{loc_data[2]:,}' if isinstance(loc_data[2], int) else str(loc_data[2])
    # Line budget: ". Lines of Code:" (16) + " (++, --)" (9) = 25 fixed chars -> 35 remaining
    loc_target = max(len(loc_net_str), 35 - len(loc_add_str) - len(loc_del_str))

    justify_format(root, 'age_data', age_data, 51)
    justify_format(root, 'repo_data', repo_data, 8)
    justify_format(root, 'contrib_data', contrib_data, 3)
    justify_format(root, 'star_data', star_data, 16)
    justify_format(root, 'commit_data', commit_data, 25)
    justify_format(root, 'follower_data', follower_data, 12)
    justify_format(root, 'loc_data', loc_net_str, loc_target)
    justify_format(root, 'loc_add', loc_add_str)
    justify_format(root, 'loc_del', loc_del_str)
    tree.write(filename, encoding='utf-8', xml_declaration=True)


def justify_format(root, element_id, new_text, length=0):
    """
    Updates element_id's text and sets element_id_dots so that
    len(dots) + len(new_text) == max(length, len(new_text)).
    """
    if isinstance(new_text, int):
        new_text = f'{new_text:,}'
    new_text = str(new_text)
    find_and_replace(root, element_id, new_text)
    just_len = max(0, length - len(new_text))
    if just_len == 0:
        dot_string = ''
    elif just_len <= 2:
        dot_string = ' ' * just_len
    else:
        dot_string = ' ' + ('.' * (just_len - 2)) + ' '
    find_and_replace(root, f'{element_id}_dots', dot_string)


def find_and_replace(root, element_id, new_text):
    """Finds the element with the given id in the SVG and replaces its text."""
    element = root.find(f".//*[@id='{element_id}']")
    if element is not None:
        element.text = new_text


def user_getter(username):
    """Returns the account GraphQL node ID for the given username."""
    query_count('user_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            id
        }
    }'''
    payload = simple_request(user_getter.__name__, query, {'login': username})
    return payload['data']['user']['id']


def follower_getter(username):
    """Returns the number of followers of the given username."""
    query_count('follower_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            followers {
                totalCount
            }
        }
    }'''
    payload = simple_request(follower_getter.__name__, query, {'login': username})
    return int(payload['data']['user']['followers']['totalCount'])


def query_count(funct_id):
    """Increments the API call counter for funct_id."""
    QUERY_COUNT[funct_id] += 1


def perf_counter(funct, *args):
    """Runs funct(*args) and returns (result, elapsed_seconds)."""
    start = time.perf_counter()
    funct_return = funct(*args)
    return funct_return, time.perf_counter() - start


def formatter(query_type, difference):
    """Prints a formatted timing line."""
    label = '{:<23}'.format('   ' + query_type + ':')
    duration = '{:>12}'.format(f'{difference:.4f} s ' if difference > 1 else f'{difference * 1000:.4f} ms')
    print(label + duration)


if __name__ == '__main__':
    init_headers()
    print('Calculation times:')
    owner_id, user_time = perf_counter(user_getter, USER_NAME)
    formatter('account data', user_time)

    age_data, age_time = perf_counter(daily_readme, datetime.date(2005, 6, 16))
    formatter('age calculation', age_time)

    loc_result, loc_time = perf_counter(loc_query, ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'], owner_id)
    loc_add, loc_del, loc_net, commit_data, was_cached = loc_result
    formatter('LOC (cached)' if was_cached else 'LOC (no cache)', loc_time)

    star_data, star_time = perf_counter(get_stars)
    formatter('stars', star_time)

    repo_data, repo_time = perf_counter(graph_repos_stars, 'repos', ['OWNER'])
    formatter('owned repos', repo_time)

    contrib_data, contrib_time = perf_counter(graph_repos_stars, 'repos', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])
    formatter('contributed repos', contrib_time)

    follower_data, follower_time = perf_counter(follower_getter, USER_NAME)
    formatter('followers', follower_time)

    loc_data = [loc_add, loc_del, loc_net]
    svg_overwrite('dark_mode.svg', age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data)
    svg_overwrite('light_mode.svg', age_data, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data)

    total_time = user_time + age_time + loc_time + star_time + repo_time + contrib_time + follower_time
    print(f'Total function time:   {total_time:.4f} s')
    print('Total GitHub GraphQL API calls:', '{:>3}'.format(sum(QUERY_COUNT.values())))
    for funct_name, count in QUERY_COUNT.items():
        print('{:<28}'.format('   ' + funct_name + ':'), '{:>6}'.format(count))
