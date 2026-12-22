#!/usr/bin/env python3
"""
O'Dwyer Capital Article Analyzer
Fetches articles from NewsAPI, analyzes them, and publishes weekly briefs
"""

import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import urlparse
try:
    from zoneinfo import ZoneInfo
    SITE_TZ = ZoneInfo("America/New_York")
except Exception:
    SITE_TZ = timezone.utc

import requests
from anthropic import Anthropic
from dateutil import parser as dateutil_parser

from brief_renderer import SERIES, headline_of, page_url, render_brief_page, update_listing_pages
from entity_tracker import enrich_archive, extract_entities, html_to_text


def _now() -> datetime:
    """Current site-local time (America/New_York, or UTC if tzdata unavailable)."""
    return datetime.now(SITE_TZ)


def _utc_now_naive() -> datetime:
    """Current UTC time as a naive datetime for NewsAPI ISO formatting."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _with_retries(fn, attempts: int = 3, base_delay: float = 2.0, label: str = "request"):
    """Run fn() with exponential backoff on transient failures."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            delay = base_delay * (2 ** (attempt - 1))
            print(f"   {label} failed (attempt {attempt}/{attempts}): {exc}; retrying in {delay:.0f}s...")
            time.sleep(delay)
    raise last_exc

class ArticleAnalyzer:
    def __init__(self, api_key: str = None, thoughts_file: str = "articles_data.json"):
        self.api_key = api_key or os.getenv('NEWSAPI_KEY')
        self.anthropic_key = os.getenv('ANTHROPIC_API_KEY')
        self.claude_client = Anthropic(api_key=self.anthropic_key) if self.anthropic_key else None
        self.thoughts_file = thoughts_file
        self.base_url = "https://newsapi.org/v2/everything"
        self.existing_articles = self.load_existing_articles()
        self.new_articles = []
        # Set by fetch_articles(); used later to phrase the AI prompt as
        # "this week (date-date)" instead of "today".
        self.window_from = None
        self.window_to = None

    def load_existing_articles(self) -> List[Dict]:
        """Load existing articles from JSON"""
        if os.path.exists(self.thoughts_file):
            try:
                with open(self.thoughts_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                print(f"WARNING: Failed to load {self.thoughts_file}: {e}")
                return []
        return []

    def get_time_window(self) -> tuple:
        """
        Determine the time window for fetching articles: everything since the
        last published brief, so a weekly cadence (or a manual workflow_dispatch
        run on any day, or a missed Monday) always picks up cleanly where the
        last brief left off, with no gaps or overlaps.

        Falls back to a straight 7-day lookback when there's no prior history
        (first run ever). Never looks back more than 30 days regardless, since
        NewsAPI's free tier only returns roughly the last month of articles -
        this just prevents a long gap from producing an empty/rejected request.
        """
        now = _utc_now_naive()

        from_date = None
        if self.existing_articles:
            latest_date_str = self.existing_articles[0].get('date', '')
            if latest_date_str:
                try:
                    latest_date = datetime.strptime(latest_date_str, "%B %d, %Y")
                except ValueError:
                    try:
                        latest_date = datetime.strptime(latest_date_str.split('T')[0], "%Y-%m-%d")
                    except ValueError:
                        latest_date = None
                if latest_date:
                    from_date = latest_date.replace(hour=0, minute=0, second=0, microsecond=0)

        if from_date is None:
            from_date = now - timedelta(days=7)

        earliest_allowed = now - timedelta(days=30)
        from_date = max(from_date, earliest_allowed)

        return from_date, now

    # Free, high-signal trade & institutional RSS/Atom feeds by series
    RSS_FEEDS = {
        'energy-transition': [
            ('Canary Media', 'https://www.canarymedia.com/rss.rss'),
            ('Utility Dive', 'https://www.utilitydive.com/feeds/news/'),
            ('PV Magazine', 'https://www.pv-magazine.com/feed/'),
            ('EIA Today in Energy', 'https://www.eia.gov/rss/todayinenergy.xml'),
            ('CleanTechnica', 'https://cleantechnica.com/feed/'),
        ],
        'emerging-tech': [
            ('MIT Technology Review', 'https://www.technologyreview.com/feed/'),
            ('IEEE Spectrum', 'https://spectrum.ieee.org/feeds/feed.rss'),
            ('Semiconductor Engineering', 'https://semiengineering.com/feed/'),
            ('Ars Technica', 'https://arstechnica.com/information-technology/feed/'),
        ],
        'materials': [
            ('The Northern Miner', 'https://www.northernminer.com/feed/'),
            ('Mining Technology', 'https://www.mining-technology.com/feed/'),
            ('Resource World', 'https://resourceworld.com/feed/'),
            ('Investing News Network', 'https://investingnews.com/feed/'),
        ],
        'space': [
            ('SpaceNews', 'https://spacenews.com/feed/'),
            ('NASA', 'https://www.nasa.gov/news-release/feed/'),
            ('Ars Technica Space', 'https://arstechnica.com/space/feed/'),
            ('NASASpaceFlight', 'https://www.nasaspaceflight.com/feed/'),
            ('SpacePolicyOnline', 'https://spacepolicyonline.com/feed/'),
            ('Payload Space', 'https://payloadspace.com/feed/'),
        ],
    }

    @staticmethod
    def _clean_html_text(raw: str, max_len: int = 600) -> str:
        text = html.unescape(re.sub(r'<[^>]+>', ' ', raw or ''))
        text = re.sub(r'\s+', ' ', text).strip()
        return text[:max_len]

    @staticmethod
    def _parse_entry_date(raw: str) -> Optional[datetime]:
        if not raw:
            return None
        try:
            tzinfos = {
                'EST': -18000, 'EDT': -14400,
                'CST': -21600, 'CDT': -18000,
                'MST': -25200, 'MDT': -21600,
                'PST': -28800, 'PDT': -25200,
            }
            dt = dateutil_parser.parse(raw, tzinfos=tzinfos)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            return None

    def fetch_rss_articles(self, from_date: datetime, to_date: datetime) -> List[Dict]:
        """Fetch recent articles from free curated trade RSS/Atom feeds."""
        headers = {'User-Agent': 'Mozilla/5.0 (compatible; ODwyerBot/1.0)'}

        def _fetch_one(item):
            slug, source_name, feed_url = item
            items_out = []
            try:
                resp = requests.get(feed_url, timeout=10, headers=headers)
                if resp.status_code != 200:
                    print(f"   RSS {source_name}: HTTP {resp.status_code}")
                    return items_out
                root = ET.fromstring(resp.content)
                entries = root.findall('.//item')
                if not entries:
                    ns = {'atom': 'http://www.w3.org/2005/Atom'}
                    entries = root.findall('.//atom:entry', ns)
                    for e in entries:
                        title = (e.findtext('atom:title', '', ns) or '').strip()
                        link_el = e.find('atom:link', ns)
                        url = (link_el.attrib.get('href', '') if link_el is not None else '').strip()
                        pub = e.findtext('atom:published', '', ns) or e.findtext('atom:updated', '', ns)
                        desc = e.findtext('atom:summary', '', ns) or e.findtext('atom:content', '', ns)
                        dt = self._parse_entry_date(pub)
                        if dt and (dt < from_date or dt > to_date):
                            continue
                        if title and url:
                            items_out.append({
                                'title': title,
                                'description': self._clean_html_text(desc),
                                'content': '',
                                'url': url,
                                'source': {'name': source_name},
                                'publishedAt': dt.isoformat() + 'Z' if dt else '',
                                'category_hint': slug,
                            })
                    return items_out

                for e in entries:
                    title = (e.findtext('title') or '').strip()
                    url = (e.findtext('link') or '').strip()
                    pub = e.findtext('pubDate') or e.findtext('{http://purl.org/dc/elements/1.1/}date') or ''
                    desc = (
                        e.findtext('{http://purl.org/rss/1.0/modules/content/}encoded')
                        or e.findtext('description')
                        or ''
                    )
                    dt = self._parse_entry_date(pub)
                    if dt and (dt < from_date or dt > to_date):
                        continue
                    if title and url:
                        items_out.append({
                            'title': title,
                            'description': self._clean_html_text(desc),
                            'content': '',
                            'url': url,
                            'source': {'name': source_name},
                            'publishedAt': dt.isoformat() + 'Z' if dt else '',
                            'category_hint': slug,
                        })
            except Exception as exc:
                print(f"   RSS {source_name} error: {exc}")
            return items_out

        jobs = [
            (slug, source_name, feed_url)
            for slug, feeds in self.RSS_FEEDS.items()
            for source_name, feed_url in feeds
        ]
        results = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for batch in pool.map(_fetch_one, jobs):
                results.extend(batch)
        print(f"Fetched {len(results)} articles from free RSS feeds")
        return results

    def fetch_usaspending_contracts(self, from_date: datetime, to_date: datetime) -> List[Dict]:
        """Fetch recent NASA prime contract awards (>= $1M) from USASpending.gov (free, no key)."""
        try:
            resp = requests.post(
                'https://api.usaspending.gov/api/v2/search/spending_by_award/',
                json={
                    'fields': [
                        'Award ID', 'Recipient Name', 'Award Amount',
                        'Awarding Agency', 'Description', 'Start Date',
                        'generated_internal_id',
                    ],
                    'filters': {
                        'time_period': [{
                            'start_date': from_date.strftime('%Y-%m-%d'),
                            'end_date': to_date.strftime('%Y-%m-%d'),
                        }],
                        'award_type_codes': ['A', 'B', 'C', 'D'],
                        'award_amounts': [{'lower_bound': 1_000_000}],
                        'agencies': [{
                            'type': 'awarding',
                            'tier': 'toptier',
                            'name': 'National Aeronautics and Space Administration',
                        }],
                    },
                    'sort': 'Award Amount',
                    'order': 'desc',
                    'limit': 10,
                    'page': 1,
                },
                timeout=12,
            )
            if resp.status_code != 200:
                print(f"   USASpending API error: HTTP {resp.status_code}")
                return []
            contracts = []
            for row in resp.json().get('results', []):
                internal_id = row.get('generated_internal_id')
                recipient = (row.get('Recipient Name') or 'Unknown contractor').title()
                amount = row.get('Award Amount') or 0
                desc = (row.get('Description') or '').strip()
                award_id = row.get('Award ID') or ''
                if not internal_id:
                    continue
                contracts.append({
                    'title': f"NASA awards ${amount:,.0f} contract to {recipient} ({award_id})",
                    'description': f"NASA prime contract {award_id} to {recipient} for ${amount:,.0f}: {desc}"[:600],
                    'content': '',
                    'url': f"https://www.usaspending.gov/award/{internal_id}",
                    'source': {'name': 'USASpending.gov (NASA)'},
                    'publishedAt': row.get('Start Date', ''),
                    'category_hint': 'space',
                })
            print(f"Fetched {len(contracts)} NASA contracts from USASpending.gov")
            return contracts
        except Exception as exc:
            print(f"   USASpending fetch error: {exc}")
            return []

    def fetch_articles(self) -> List[Dict]:
        """Fetch articles from free trade RSS feeds, USASpending.gov, and NewsAPI"""
        from_date, to_date = self.get_time_window()
        self.window_from, self.window_to = from_date, to_date
        from_str = from_date.isoformat() + "Z"
        to_str = to_date.isoformat() + "Z"

        print(f"Fetching articles from {from_str} to {to_str}")

        all_articles = []
        seen_urls = set()

        def _add_unique(items: List[Dict]):
            for article in items:
                for field in ('title', 'description', 'content', 'url'):
                    article[field] = article.get(field) or ''
                if not isinstance(article.get('source'), dict):
                    article['source'] = {}
                url = article['url']
                if url and url not in seen_urls and not self.is_blocked_source(url):
                    all_articles.append(article)
                    seen_urls.add(url)

        # 1. Free trade RSS feeds + USASpending NASA contracts first (higher signal)
        _add_unique(self.fetch_rss_articles(from_date, to_date))
        _add_unique(self.fetch_usaspending_contracts(from_date, to_date))

        # 2. Supplement with NewsAPI if configured
        if not self.api_key:
            print("WARNING: NEWSAPI_KEY not set; using free RSS & USASpending sources only")
            print(f"Fetched {len(all_articles)} total articles")
            return all_articles

        # Four queries, one per series (free tier allows 100 requests/day).
        # The materials and space queries are dedicated so neither is starved
        # or swallowed by the general tech query.
        queries = [
            "(renewable OR energy OR battery OR storage) AND (transition OR investment)",
            "(AI OR quantum OR semiconductor OR chips OR computing) AND (innovation OR emerging)",
            "(\"advanced materials\" OR composites OR graphene OR lithium OR \"rare earth\" OR mining OR alloy) AND (market OR manufacturing OR \"supply chain\") AND NOT (bitcoin OR crypto OR \"data mining\" OR \"sales content\" OR marketing)",
            "(spacecraft OR \"launch vehicle\" OR rocket OR \"space contract\" OR satellite OR \"low earth orbit\" OR SpaceX OR \"Rocket Lab\" OR NASA OR \"Space Force\") AND (launch OR contract OR mission OR orbit OR propulsion OR payload) AND NOT (\"storage space\" OR \"office space\" OR \"parking space\" OR \"disk space\")"
        ]

        failed_queries = 0
        for query in queries:
            try:
                def _get():
                    resp = requests.get(
                        self.base_url,
                        params={
                            'q': query,
                            'from': from_str,
                            'to': to_str,
                            'sortBy': 'relevancy',
                            'language': 'en',
                            # A week's worth of news needs more than NewsAPI's default
                            # 20-result page to avoid capping candidate volume.
                            'pageSize': 100,
                            'apiKey': self.api_key
                        },
                        timeout=15
                    )
                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise requests.HTTPError(f"NewsAPI HTTP {resp.status_code}", response=resp)
                    return resp

                response = _with_retries(_get, attempts=3, base_delay=2.0, label="NewsAPI")

                if response.status_code == 200:
                    _add_unique(response.json().get('articles', []))
                else:
                    failed_queries += 1
                    print(f"NewsAPI error: {response.status_code} - {response.text[:200]}")
            except Exception as e:
                failed_queries += 1
                print(f"Error fetching articles for '{query}': {e}")

        if failed_queries == len(queries) and not all_articles:
            raise RuntimeError("All NewsAPI queries failed and no fallback RSS articles were fetched")

        print(f"Fetched {len(all_articles)} total articles")
        return all_articles

    # Ephemeral aggregators & low-signal consumer/junk domains - never cite these
    BLOCKED_DOMAINS = {
        'biztoc.com', 'news.google.com', 'slickdeals.net',
        'naturalnews.com', 'yahoo.com', 'finance.yahoo.com', 'entertainment.yahoo.com',
        'cnet.com', 'gizmodo.com', 'techradar.com',
    }

    # Don't publish a brief built on fewer live sources than this - a one-source
    # "brief" is just a reprint of that source, not analysis. Raised from 3 for
    # the weekly cadence, where a week of news should easily clear this bar.
    MIN_LIVE_SOURCES = 5

    def is_blocked_source(self, url: str) -> bool:
        try:
            domain = urlparse(url).netloc.lower()
            domain = domain[4:] if domain.startswith('www.') else domain
            return domain in self.BLOCKED_DOMAINS
        except Exception:
            return True

    def verify_url(self, url: str, timeout: int = 6, session: Optional[requests.Session] = None) -> bool:
        """Check that a source URL actually resolves before we cite it"""
        headers = {'User-Agent': 'Mozilla/5.0 (compatible; ODwyerBot/1.0)'}
        client = session or requests
        try:
            with client.head(url, timeout=timeout, allow_redirects=True, headers=headers) as r:
                status = r.status_code
            if status in (405, 501):  # HEAD not allowed - retry with GET
                with client.get(url, timeout=timeout, stream=True, headers=headers) as r:
                    status = r.status_code
            # 403 usually means bot-blocking, not a dead page - treat as alive
            return status < 400 or status == 403
        except Exception:
            return False

    def filter_live_articles(self, articles: List[Dict], limit: int = 25) -> List[Dict]:
        """Keep only articles whose links are verified live (checks up to `limit` * 2 concurrently)"""
        candidates = [
            a for a in articles
            if a.get('url') and not self.is_blocked_source(a['url'])
        ][:limit * 2]
        if not candidates:
            return []

        live = []
        with requests.Session() as session:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda a: self.verify_url(a['url'], session=session), candidates))

        for a, ok in zip(candidates, results):
            if ok:
                live.append(a)
                if len(live) >= limit:
                    break
            else:
                print(f"   Dropping dead/unreachable source: {a['url'][:90]}")
        return live

    def categorize_article(self, article: Dict) -> Optional[str]:
        """Categorize article into Energy, Technology, Innovation (Materials), or Space"""
        text = (
            article.get('title', '').lower() +
            ' ' +
            article.get('description', '').lower()
        ).lower()

        # All lists use word-boundary regexes. Substring matching caused miscategorization:
        # "ai" matched inside "chain"/"said", "wind" inside "window", and bare
        # "material(s)" matched junk like "sales materials" / "marketing materials".
        energy_patterns = [
            r'\benergy\b', r'\bbatter(y|ies)\b', r'\bstorage\b', r'renewable', r'\bsolar\b',
            r'\bwind\b', r'\bgrid\b', r'\btransition\b'
        ]
        tech_patterns = [
            r'\bai\b', r'digital', r'technolog', r'quantum',
            r'\bchips?\b', r'semiconductor'
        ]
        innovation_patterns = [
            r'advanced material', r'raw material', r'battery material', r'nanomaterial',
            r'critical mineral', r'graphene', r'composite', r'\balloy\b', r'rare earth',
            r'metallurg', r'\bpolymer\b', r'\bceramic\b', r'\blithium\b',
            r'(?<!data )(?<!bitcoin )(?<!crypto )mining', r'manufacturing'
        ]
        space_patterns = [
            r'spacecraft', r'launch vehicle', r'(rocket|orbital|space|satellite) launch',
            r'\brocket(s)?\b', r'\bsatellite(s)?\b', r'constellation', r'propulsion',
            r'payload', r'low earth orbit', r'\borbit(al)?\b', r'space station',
            r'space force', r'\bnasa\b', r'spacex', r'rocket lab', r'blue origin',
            r'starlink', r'space contract', r'commercial space', r'cislunar', r'\blunar\b'
        ]

        energy_score = sum(1 for p in energy_patterns if re.search(p, text))
        tech_score = sum(1 for p in tech_patterns if re.search(p, text))
        innovation_score = sum(1 for p in innovation_patterns if re.search(p, text))
        space_score = sum(1 for p in space_patterns if re.search(p, text))

        scores = {
            'Energy': energy_score,
            'Technology': tech_score,
            'Innovation': innovation_score,
            'Space': space_score,
        }
        # No keyword match at all -> not our beat; drop it rather than polluting a category
        return max(scores, key=scores.get) if max(scores.values()) > 0 else None

    def extract_key_themes(self, titles: List[str]) -> List[str]:
        """Extract key themes from article titles using word-boundary patterns"""
        themes = []
        all_text = ' '.join(titles).lower()

        # Theme patterns across all three series (Energy Transition, Emerging Tech, Materials)
        theme_patterns = [
            (r'\bai\b|artificial intelligence', 'artificial intelligence'),
            (r'quantum', 'quantum computing'),
            (r'\bbatter(y|ies)\b', 'battery technology'),
            (r'renewable', 'renewable energy'),
            (r'\bsolar\b', 'solar energy'),
            (r'\bwind\b', 'wind energy'),
            (r'\bstorage\b', 'energy storage'),
            (r'semiconductor', 'semiconductor'),
            (r'\bchips?\b', 'chip manufacturing'),
            (r'\bgrid\b', 'power grid'),
            (r'electric', 'electrification'),
            (r'fusion', 'fusion energy'),
            (r'launch vehicle|rocket launch|orbital launch|booster|payload', 'launch vehicles'),
            (r'spacecraft|capsule|lander|rover|space station', 'spacecraft & missions'),
            (r'space contract|space force|\bnasa\b|procurement|award', 'space contracts'),
            (r'satellite|constellation|starlink|direct-to-cell', 'satellite infrastructure'),
            (r'propulsion|thruster', 'propulsion systems'),
            (r'lunar|cislunar|artemis|mars', 'lunar & deep space'),
            (r'\bspace\b', 'space technology'),
            (r'rare earth', 'rare earths'),
            (r'\blithium\b', 'lithium supply'),
            (r'critical mineral', 'critical minerals'),
            (r'graphene', 'graphene'),
            (r'composite', 'advanced composites'),
            (r'\balloy\b', 'specialty alloys'),
            (r'(?<!data )(?<!bitcoin )(?<!crypto )mining', 'mineral mining'),
            (r'supply chain', 'supply chains'),
        ]

        for pattern, theme in theme_patterns:
            if re.search(pattern, all_text) and theme not in themes:
                themes.append(theme)

        return themes[:3]  # Return up to 3 unique themes

    def generate_ai_excerpt(self, category: str, themes: List[str], articles: List[Dict]) -> str:
        """Generate a factual, concise excerpt using Claude AI based on brief content"""
        if not self.claude_client:
            return self.generate_professional_excerpt(category, articles)

        try:
            # Prepare article summaries for context
            article_titles = [a.get('title', '') for a in articles[:5]]
            article_summaries = "\n".join([f"- {title}" for title in article_titles])

            prompt = f"""You are helping create investment briefing excerpts for O'Dwyer Capital.

Based on this brief's themes and articles, generate a SHORT, FACTUAL excerpt (2-3 sentences max) that:
1. States specific market trends or developments
2. Includes concrete details (market size, growth %, timelines if available)
3. Is written for investment professionals
4. Feels like a headline summary, not a marketing tagline

Category: {category}
Themes: {', '.join(themes)}
Articles:
{article_summaries}

Generate ONLY the excerpt text, nothing else. No quotes, no preamble."""

            message = _with_retries(
                lambda: self.claude_client.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=150,
                    messages=[
                        {"role": "user", "content": prompt}
                    ]
                ),
                attempts=3,
                base_delay=3.0,
                label="Claude excerpt",
            )

            excerpt = message.content[0].text.strip()
            print(f"   Generated AI excerpt: {excerpt}")
            return excerpt

        except Exception as e:
            print(f"   Error generating AI excerpt: {e}")
            return self.generate_professional_excerpt(category, articles)

    def extract_key_insights(self, articles: List[Dict]) -> List[str]:
        """Extract key insights from actual article descriptions"""
        insights = []

        for article in articles[:10]:  # Look at top 10 articles
            description = article.get('description', '')

            if description:
                # Extract first sentence as key insight
                sentences = description.split('.')
                key_sentence = sentences[0].strip()

                # Only include substantial insights (>15 chars, <200 chars to avoid truncation)
                if 15 < len(key_sentence) < 200:
                    insights.append(key_sentence)

        # Remove duplicates while preserving order
        seen = set()
        unique_insights = []
        for insight in insights:
            if insight not in seen:
                seen.add(insight)
                unique_insights.append(insight)

        return unique_insights

    def generate_professional_excerpt(self, category: str, articles: List[Dict]) -> str:
        """Generate excerpt based on actual article content, not templates"""
        if not articles:
            # Fallback descriptions if no articles
            defaults = {
                'Energy': "Recent developments in renewable energy and grid infrastructure transforming market dynamics",
                'Technology': "Emerging technology trends reshaping competitive landscapes and investor priorities",
                'Innovation': "Breakthrough innovations creating new investment opportunities across sectors"
            }
            return defaults.get(category, defaults['Innovation'])

        # Extract real insights from article descriptions
        insights = self.extract_key_insights(articles)

        if insights and len(insights) >= 2:
            # Combine top 2-3 insights into a coherent excerpt
            excerpt_parts = insights[:3]
            excerpt = "; ".join(excerpt_parts)
            # Capitalize first letter
            excerpt = excerpt[0].upper() + excerpt[1:] if excerpt else ""
            if not excerpt.endswith('.'):
                excerpt += "."
            return excerpt

        # Fallback to theme-based if no good insights found
        titles = [a.get('title', '') for a in articles[:5]]
        themes = self.extract_key_themes(titles)

        if themes:
            theme_text = ' and '.join(themes)
            summaries = {
                'Energy': f"Key developments in {theme_text} reshaping the energy sector and creating investment opportunities",
                'Technology': f"Important trends in {theme_text} impacting technology investments and competitive positioning",
                'Innovation': f"Breakthrough progress in {theme_text} creating emerging market opportunities"
            }
            return summaries.get(category, summaries['Innovation'])

        # Final fallback
        return "Strategic market developments creating new investment opportunities"

    def next_id(self) -> int:
        """Return a unique incrementing id (accounts for multiple briefs in one run)"""
        existing_ids = [a.get('id', 0) for a in self.existing_articles if isinstance(a.get('id'), int)]
        base = max(existing_ids) if existing_ids else 0
        self._ids_assigned_this_run = getattr(self, '_ids_assigned_this_run', 0) + 1
        return base + self._ids_assigned_this_run

    def find_related_briefs(self, slug: str, themes: List[str], limit: int = 3) -> List[Dict]:
        """Find prior briefs in the same category or with overlapping themes, newest first"""
        related = []
        theme_set = {t.lower() for t in (themes or [])}

        for brief in self.existing_articles:
            b_slug = brief.get('slug', '')
            b_themes = {t.lower() for t in brief.get('themes', [])}
            if b_slug == slug or (theme_set & b_themes):
                url = brief.get('url')
                if not url:
                    # Reconstruct the dated filename from the brief's date
                    try:
                        d = datetime.strptime(brief.get('date', ''), "%B %d, %Y")
                        url = f"{b_slug}-{d.strftime('%Y-%m-%d')}.html"
                    except Exception:
                        continue
                related.append({
                    'title': brief.get('title', ''),
                    'date': brief.get('date', ''),
                    'excerpt': brief.get('excerpt', ''),
                    'url': url
                })
            if len(related) >= limit:
                break

        return related

    def generate_article_body(self, category: str, themes: List[str], articles: List[Dict],
                              trend_analysis: Dict, related_briefs: List[Dict]) -> str:
        """Generate the FULL article body HTML using Claude, based on this week's news.

        This is the core fix for duplicate articles: previously only the excerpt was
        AI-generated and the article page was a copy of a static template. Now the
        entire body is written fresh from the week's fetched articles.
        """
        if not self.claude_client:
            print("   WARNING: No ANTHROPIC_API_KEY - falling back to insight-based body")
            return self.generate_fallback_body(category, articles)

        # This week's source material, numbered. The model cites by NUMBER, never by
        # URL - models mis-transcribe long URLs (a one-digit typo = dead link on the site).
        cited = articles[:20]
        source_lines = []
        for i, a in enumerate(cited, 1):
            title = a.get('title', '')
            desc = (a.get('description') or '')[:600]
            src = a.get('source', {}).get('name', 'Unknown')
            source_lines.append(f"[{i}] TITLE: {title}\n    SOURCE: {src}\n    SUMMARY: {desc}")
        source_material = "\n".join(source_lines)

        # Prior coverage so the model writes what's NEW, not a rehash
        prior_lines = []
        for rb in related_briefs:
            prior_lines.append(f"- \"{rb['title']}\" ({rb['date']}): {rb['excerpt']}")
        prior_coverage = "\n".join(prior_lines) if prior_lines else "None - this is the first brief in this category."

        if self.window_from and self.window_to:
            week_range_str = f"{self.window_from.strftime('%B %d')}-{self.window_to.strftime('%B %d, %Y')}"
        else:
            week_range_str = _now().strftime("%B %d, %Y")

        space_focus = ""
        if category == "Space":
            space_focus = (
                "\n7. For this Space brief, specifically organize/highlight coverage across: "
                "(a) Launch (vehicles, cadence, reusability, payload capacity), "
                "(b) Spacecraft & Orbital Systems (satellites, buses, propulsion, missions), and "
                "(c) Space Industry Contracts & Economics (NASA, Space Force/DoD, and commercial awards/backlogs) "
                "whenever supported by this week's sources."
            )

        prompt = f"""You are the research analyst for O'Dwyer Capital, a private family investment office. Write this week's ({week_range_str}) {category} investment brief as an HTML fragment.

THIS WEEK'S NEWS (your ONLY source material - every claim must come from these):
{source_material}

CURRENT THEMES: {', '.join(themes) if themes else 'n/a'}
NEW THEMES vs prior briefs: {', '.join(trend_analysis.get('new_themes', [])) or 'none'}
ACCELERATING THEMES: {', '.join(trend_analysis.get('accelerating_themes', [])) or 'none'}

PRIOR O'DWYER COVERAGE (do NOT repeat this analysis - focus on what has CHANGED or emerged since):
{prior_coverage}

REQUIREMENTS:
1. 900-1400 words, written for investment professionals. Factual, specific, no marketing fluff.
2. Structure with these tags only: <h2>, <h3>, <p>, <strong>, <a>. No <html>, <head>, <body>, or <div> wrappers.
3. Sections: an opening <h2> headline specific to this week's developments (NOT a generic category name), <h3>Executive Summary</h3>, <h2>Key Developments</h2> (3-5 subsections), <h2>Investment Implications</h2> including risk factors.
4. Link claims to sources inline by NUMBER: <a href="[N]" target="_blank">anchor text</a> where N is the source number above (e.g. <a href="[3]" target="_blank">the report</a>). NEVER write out a URL - use only the bracketed number as the href.
5. Include concrete figures (market sizes, growth rates, timelines) ONLY when they appear in the source material. Never invent numbers.
6. Where prior coverage exists, add one short paragraph noting how this week's developments extend or diverge from it.{space_focus}

Output ONLY the HTML fragment. No markdown, no code fences, no preamble."""

        try:
            message = _with_retries(
                lambda: self.claude_client.messages.create(
                    model=os.getenv('ARTICLE_MODEL', 'claude-haiku-4-5-20251001'),
                    max_tokens=4000,
                    messages=[{"role": "user", "content": prompt}]
                ),
                attempts=3,
                base_delay=4.0,
                label="Claude body",
            )
            body = message.content[0].text.strip()
            # Strip accidental code fences
            body = re.sub(r'^```(?:html)?\s*|\s*```$', '', body).strip()

            # Substitute numbered tokens with the EXACT source URLs (byte-for-byte)
            for i, a in enumerate(cited, 1):
                url = a.get('url', '')
                body = body.replace(f'href="[{i}]"', f'href="{url}"')
                body = body.replace(f"href='[{i}]'", f'href="{url}"')

            # Safety net: any anchor whose href is not one of our verified URLs
            # (a hallucinated or leftover link) is unwrapped to plain text.
            allowed = {a.get('url', '') for a in cited}
            def _scrub(m):
                return m.group(0) if m.group(1) in allowed else m.group(2)
            body = re.sub(r'<a\s+[^>]*href="([^"]*)"[^>]*>(.*?)</a>', _scrub, body, flags=re.DOTALL)

            print(f"   Generated AI article body ({len(body)} chars)")
            return body
        except Exception as e:
            print(f"   ERROR generating AI article body after retries: {e}")
            return ""

    def generate_fallback_body(self, category: str, articles: List[Dict]) -> str:
        """Non-AI fallback: build a body from this week's actual articles so content is still unique per week"""
        today_str = _now().strftime("%B %d, %Y")
        parts = [f"<h2>{category} Investment Brief &mdash; Week of {today_str}</h2>",
                 "<h3>This Week's Developments</h3>"]
        for a in articles[:8]:
            title = a.get('title', '')
            desc = (a.get('description') or '').strip()
            url = a.get('url', '')
            src = a.get('source', {}).get('name', '')
            if title and url:
                parts.append(f'<p><strong><a href="{url}" target="_blank">{title}</a></strong> ({src})</p>')
                if desc:
                    parts.append(f"<p>{desc}</p>")
        return "\n".join(parts)

    SITE_URL = "https://www.odwyercapital.com"

    def generate_sitemap(self) -> str:
        """Regenerate sitemap.xml including every published article"""
        today = _now().strftime("%Y-%m-%d")
        entries = [(page_url("index.html"), today),
                   (page_url("thoughts.html"), today),
                   (page_url("contact.html"), today)]
        for a in self.existing_articles:
            u = a.get('url')
            if not u:
                continue
            try:
                lastmod = datetime.strptime(a.get('date', ''), "%B %d, %Y").strftime("%Y-%m-%d")
            except Exception:
                lastmod = today
            entries.append((page_url(u), lastmod))

        urls = "\n".join(
            f"  <url>\n    <loc>{loc}</loc>\n    <lastmod>{lastmod}</lastmod>\n  </url>"
            for loc, lastmod in entries
        )
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
               f'{urls}\n</urlset>\n')
        path = os.path.join(os.path.dirname(__file__), 'sitemap.xml')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(xml)
        print(f"Generated sitemap.xml with {len(entries)} URLs")
        return path

    def generate_feed(self) -> str:
        """Regenerate RSS feed (feed.xml) from the most recent published briefs"""
        def esc(s):
            return (s or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

        items = []
        for a in self.existing_articles[:20]:
            u = a.get('url')
            if not u:
                continue
            try:
                pub = datetime.strptime(a.get('date', ''), "%B %d, %Y").strftime("%a, %d %b %Y 13:30:00 GMT")
            except Exception:
                continue
            link = page_url(u)
            items.append(
                f"    <item>\n"
                f"      <title>{esc(a.get('headline') or a.get('title', ''))} — {esc(a.get('date', ''))}</title>\n"
                f"      <link>{link}</link>\n"
                # Guids keep the original .html address so feed readers don't list old briefs again
                f"      <guid isPermaLink=\"false\">{self.SITE_URL}/{u}</guid>\n"
                f"      <pubDate>{pub}</pubDate>\n"
                f"      <description>{esc(a.get('excerpt', ''))}</description>\n"
                f"    </item>"
            )

        feed = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<rss version="2.0">\n'
                '  <channel>\n'
                "    <title>O'Dwyer Capital — Investment Briefs</title>\n"
                f'    <link>{page_url("thoughts.html")}</link>\n'
                "    <description>Weekly investment briefs on energy transition, emerging technology, strategic materials, and space from O'Dwyer Capital.</description>\n"
                '    <language>en-us</language>\n'
                + "\n".join(items) + "\n"
                '  </channel>\n'
                '</rss>\n')
        path = os.path.join(os.path.dirname(__file__), 'feed.xml')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(feed)
        print(f"Generated feed.xml with {len(items)} items")
        return path

    def generate_llms_txt(self) -> str:
        """Regenerate llms.txt: a plain-text guide to the site and every brief, for AI assistants"""
        briefs = []
        for a in self.existing_articles:
            try:
                briefs.append((datetime.strptime(a.get('date', ''), "%B %d, %Y"), a))
            except Exception:
                continue
        briefs.sort(key=lambda x: x[0], reverse=True)

        def line(d, a, excerpt=False):
            text = f"- [{a.get('headline') or a.get('title', '')}]({page_url(a['url'])}): {d.strftime('%B %d, %Y').replace(' 0', ' ')}"
            return f"{text}. {a.get('excerpt', '')}" if excerpt else text

        latest_day = briefs[0][0] if briefs else None
        parts = [
            "# O'Dwyer Capital",
            "",
            "> O'Dwyer Capital is a family investment office backing the energy transition, emerging "
            "technology and strategic materials shifts of the next twenty years, with patient capital "
            "(5-20 year thesis horizon) and research published every week.",
            "",
            "Every Monday we publish an investment brief for each of four series: Energy Transition "
            "(renewables, storage, grid), Emerging Tech (AI infrastructure, semiconductors, quantum), "
            "Materials (rare earths, graphene, critical mineral supply chains), and Space "
            "(launch vehicles, spacecraft, satellite infrastructure, space industry contracts). Each brief "
            "has an executive summary, key developments with cited sources, investment implications and "
            "risk factors. Briefs are personal perspectives for informational purposes only, not "
            "investment advice.",
            "",
            "## Site",
            "",
            f"- [Home]({page_url('index.html')}): who we are, our approach and focus areas",
            f"- [Research]({page_url('thoughts.html')}): searchable archive of every brief",
            f"- [Contact]({page_url('contact.html')}): investment opportunities, partnerships and research inquiries",
            f"- [RSS feed]({self.SITE_URL}/feed.xml): the latest briefs",
            "",
            "## Latest briefs",
            "",
            *[line(d, a, excerpt=True) for d, a in briefs if d == latest_day],
        ]
        for slug, name in SERIES.items():
            parts += ["", f"## {name} archive", "",
                      *[line(d, a) for d, a in briefs if a.get('slug') == slug and d != latest_day]]

        path = os.path.join(os.path.dirname(__file__), 'llms.txt')
        with open(path, 'w', encoding='utf-8') as f:
            f.write("\n".join(parts) + "\n")
        print(f"Generated llms.txt with {len(briefs)} briefs")
        return path

    def analyze_historical_trends(self, category_slug: str, current_themes: List[str]) -> Dict:
        """Analyze trends from historical briefs in this category"""
        historical_themes = {}
        category_briefs = [b for b in self.existing_articles if category_slug.lower() in b.get('slug', '').lower()]

        # Extract themes from the 10 most recent historical briefs (existing_articles is newest-first)
        for brief in category_briefs[:10]:
            excerpt = brief.get('excerpt', '').lower()
            for theme in current_themes:
                if theme.lower() in excerpt:
                    historical_themes[theme] = historical_themes.get(theme, 0) + 1

        # Identify new vs ongoing themes
        new_themes = [t for t in current_themes if historical_themes.get(t, 0) == 0]
        ongoing_themes = [t for t in current_themes if historical_themes.get(t, 0) > 0]
        accelerating_themes = [t for t in current_themes if historical_themes.get(t, 0) >= 2]

        return {
            'new_themes': new_themes,
            'ongoing_themes': ongoing_themes,
            'accelerating_themes': accelerating_themes,
            'historical_context': f"Based on analysis of {len(category_briefs)} historical briefs"
        }

    def create_brief(self, category: str, articles: List[Dict]) -> Dict:
        """Create an analytical brief from articles in a category"""
        if not articles:
            return None

        # Drop blocked aggregators and verify every candidate link is live
        # BEFORE anything cites it - dead links never reach the site.
        total = len(articles)
        articles = self.filter_live_articles(articles)
        print(f"   Source validation: {len(articles)} live of {total} fetched")
        if len(articles) < self.MIN_LIVE_SOURCES:
            print(f"   Skipped {category}: only {len(articles)} live sources "
                  f"(minimum {self.MIN_LIVE_SOURCES} required for a credible brief)")
            return None

        # Summarize key themes across up to 15 live titles (not just 5)
        titles = [a.get('title', '') for a in articles[:15]]
        sources = [a.get('source', {}).get('name', '') for a in articles[:3]]

        # Extract current themes
        current_themes = self.extract_key_themes(titles)

        # Map category name to slug for trend analysis
        category_slug_map = {
            'Energy': 'energy-transition',
            'Technology': 'emerging-tech',
            'Innovation': 'materials',
            'Space': 'space',
        }
        category_slug = category_slug_map.get(category, category.lower().replace(' ', '-'))

        # Analyze historical trends BEFORE calling Claude so skipped categories don't burn API tokens
        trend_analysis = self.analyze_historical_trends(category_slug, current_themes)
        if not (trend_analysis['new_themes'] or trend_analysis['accelerating_themes']):
            print(f"   Skipped {category_slug}: No new or accelerating themes since recent briefs")
            return None

        # Generate AI excerpt based on brief content and themes
        excerpt = self.generate_ai_excerpt(category, current_themes, articles)

        # If the model balked at the source material (meta-commentary instead of an
        # excerpt), the day's sources were junk - skip rather than publish the refusal
        refusal_markers = ['provided articles', 'cannot generate', 'unable to generate',
                           'article selection', 'lack substantive', 'does not support',
                           'do not contain', 'i cannot', 'not enough information']
        if any(m in excerpt.lower() for m in refusal_markers):
            print(f"   Skipped {category}: excerpt generation rejected the source material")
            return None

        # Find related prior briefs (used for linking + so the body focuses on what's new)
        related_briefs = self.find_related_briefs(category_slug, current_themes)

        # Generate the FULL article body from today's news
        body_html = self.generate_article_body(category, current_themes, articles,
                                               trend_analysis, related_briefs)
        if not body_html:
            print(f"   Skipped {category_slug}: AI article body generation failed")
            return None

        # Build trend context for the brief
        trend_context = []
        if trend_analysis['new_themes']:
            trend_context.append(f"New developments: {', '.join(trend_analysis['new_themes'])}")
        if trend_analysis['accelerating_themes']:
            trend_context.append(f"Accelerating trends: {', '.join(trend_analysis['accelerating_themes'])}")

        now = _now()
        today_iso = now.strftime("%Y-%m-%d")

        # Display names matching the article page templates, so the listing title
        # and the page header agree (was: "Innovation" listing vs "Materials" page)
        display_map = {
            'Energy': 'Energy Transition',
            'Technology': 'Emerging Tech',
            'Innovation': 'Materials',
            'Space': 'Space',
        }

        brief = {
            "id": self.next_id(),
            "title": f"{display_map.get(category, category)} Investment Brief",
            "slug": category_slug,
            "date": now.strftime("%B %d, %Y"),
            "url": f"{category_slug}-{today_iso}.html",
            "excerpt": excerpt,
            "body_html": body_html,
            "related_briefs": related_briefs,
            "tags": [category],
            "source": "O'Dwyer Analysis",
            "analysis_type": "analytical",
            "themes": current_themes if current_themes else ["Growth"],
            "entities": extract_entities(
                f"{display_map.get(category, category)} {excerpt} {html_to_text(body_html)}",
                limit=8,
            ),
            "investment_relevance": "high",
            "article_count": len(articles),
            "primary_sources": list(set(sources))[:3],
            "trend_analysis": trend_analysis,
            "trend_context": trend_context
        }

        return brief

    def update_articles_json(self, briefs: List[Dict]) -> Optional[str]:
        """Update articles_data.json with new briefs (deduplicated by url; body_html lives in the HTML file)"""
        for brief in briefs:
            if brief:
                entry = {k: v for k, v in brief.items() if k not in ('body_html', 'related_briefs')}
                # Replace any existing entry with the same url (safe for same-day re-runs)
                self.existing_articles = [
                    a for a in self.existing_articles if a.get('url') != entry.get('url')
                ]
                self.existing_articles.insert(0, entry)

        output_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.thoughts_file)

        try:
            with open(output_path, 'w', encoding='utf-8') as f:
                json.dump(self.existing_articles, f, indent=2)
            print(f"Updated {output_path} with {len(briefs)} new briefs")
            return output_path
        except Exception as e:
            print(f"Error writing articles_data.json: {e}")
            return None

    def generate_html_files(self, briefs: List[Dict] = None) -> List[str]:
        """Render a dated page for each new brief using templates/brief.html (see brief_renderer.py)"""
        if not briefs:
            # No new briefs created, don't generate any HTML files
            return []

        generated_files = []
        base_path = os.path.dirname(os.path.abspath(__file__))

        for brief in briefs:
            slug = brief.get('slug', '')
            body_html = brief.get('body_html', '')
            dst_file = brief.get('url') or f"{slug}-{_now().strftime('%Y-%m-%d')}.html"
            if not body_html:
                print(f"WARNING: no body generated for {slug}; "
                      f"skipping {dst_file} to avoid publishing a duplicate")
                continue

            try:
                # The headline is stored in articles_data.json for the homepage and Thoughts listings
                brief['headline'] = headline_of(body_html, brief.get('title', ''))
                # Related briefs and previous/next links come from this week's briefs plus the archive
                html_content = render_brief_page(brief, body_html, briefs + self.existing_articles)
                with open(os.path.join(base_path, dst_file), 'w', encoding='utf-8') as f:
                    f.write(html_content)
                generated_files.append(dst_file)
                print(f"Generated: {dst_file}")
            except Exception as e:
                print(f"Error generating {dst_file}: {e}")

        return generated_files

    def run(self) -> Dict:
        """Execute the publishing pipeline"""
        print("=" * 60)
        print("Starting O'Dwyer Capital Article Analyzer...")
        print("=" * 60)

        # Fetch articles from NewsAPI
        print("\n1. Fetching articles from NewsAPI...")
        try:
            articles = self.fetch_articles()
        except Exception as e:
            print(f"ERROR: NewsAPI fetch failed: {e}")
            return {'status': 'error', 'error': str(e), 'publication_date': _now().isoformat()}

        if not articles:
            print("No articles fetched. Skipping brief generation.")
            return {'status': 'no_articles', 'publication_date': _now().isoformat()}

        # Categorize articles
        print("\n2. Categorizing articles...")
        categorized = {'energy-transition': [], 'emerging-tech': [], 'materials': [], 'space': []}

        for article in articles:
            hint = article.get('category_hint')
            if hint in categorized:
                categorized[hint].append(article)
                continue
            category = self.categorize_article(article)
            # Map Energy to energy-transition, Technology to emerging-tech, Innovation to materials, Space to space
            if category == 'Energy':
                categorized['energy-transition'].append(article)
            elif category == 'Technology':
                categorized['emerging-tech'].append(article)
            elif category == 'Innovation':
                categorized['materials'].append(article)
            elif category == 'Space':
                categorized['space'].append(article)

        for cat, arts in categorized.items():
            print(f"   {cat}: {len(arts)} articles")

        # Create briefs
        print("\n3. Creating analytical briefs...")
        briefs = []
        category_names = {
            'energy-transition': 'Energy',
            'emerging-tech': 'Technology',
            'materials': 'Innovation',
            'space': 'Space',
        }
        for category, articles_list in categorized.items():
            brief = self.create_brief(category_names[category], articles_list)
            if brief:
                briefs.append(brief)
                print(f"   Created brief: {brief['title']} (NEW/ACCELERATING themes found)")

        # Generate dated HTML files FIRST, so the JSON only lists articles that actually exist
        print("\n4. Generating dated HTML files...")
        html_files = self.generate_html_files(briefs)
        published_briefs = [b for b in briefs if b.get('url') in html_files]

        # Update JSON only for successfully generated articles
        print("\n5. Updating articles_data.json...")
        json_path = self.update_articles_json(published_briefs)
        enrich_archive(os.path.dirname(os.path.abspath(__file__)))

        # Keep search engines, AI crawlers and feed readers up to date
        print("\n6. Regenerating sitemap.xml, feed.xml, llms.txt and the brief listings...")
        self.generate_sitemap()
        self.generate_feed()
        self.generate_llms_txt()
        update_listing_pages(self.existing_articles, os.path.dirname(os.path.abspath(__file__)))

        summary = {
            'articles_fetched': len(articles),
            'briefs_created': len(published_briefs),
            'html_files_created': len(html_files),
            'files': html_files,
            'publication_date': _now().isoformat(),
            'status': 'success'
        }

        print("\n" + "=" * 60)
        print("PUBLICATION COMPLETE")
        print("=" * 60)
        print(f"Articles fetched: {len(articles)}")
        print(f"Briefs created: {len(published_briefs)}")
        print(f"HTML files: {', '.join(html_files)}")

        return summary


def main():
    analyzer = ArticleAnalyzer()
    summary = analyzer.run()
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    if summary.get('status') == 'error':
        sys.exit(1)


if __name__ == '__main__':
    main()
