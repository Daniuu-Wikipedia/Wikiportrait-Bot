# -*- coding: utf-8 -*-
"""
Created on Wed Feb 10 19:38:55 2021

@author: Daniuu

This is a script that should make it easier to process requests done through Wikiportret.

The bot will do a couple of tasks:
    1) It will create a new category for the name of the person on the image
    2) It will post the image and category created in 1 to a Wikidata-item
    3) It will attempt to place the image in the Infobox on Wikipedia
    4) Generate a standard e-mail (to be implemented)

WHO MAKES WHICH EDIT
    Only calls to the Wikidata API can trigger maxlag (see MaxlagError); the other wikis are never expected to.
    Therefore:
    * Edits on the Dutch Wikipedia (placing the image in the article) and on Commons are always made by the
      operator, with their own OAuth tokens, during the first attempt. These never have to be postponed.
    * The exceptions are everything that depends on Wikidata: the Wikidata edits themselves, and creating & adding
      the category on Commons (which is connected to Wikidata and therefore can get delayed by it).
      If these are postponed (status 'maxlag') they may be finished later by the maxlag handler, with the tokens of
      the operator if still available, otherwise by the bot account (see Wikiportret_core_web_link.WebImage).
    This is why __call__ works in two phases: operator_steps (Commons except the category, Dutch Wikipedia) and
    wikidata_steps (Wikidata, category). In the web interface the qid and claims are loaded from Wikidata before the
    operator can submit, so neither phase has to read from Wikidata again (reuse_claims). The bot account can only
    be asked to do phase 2: its clients for the Dutch Wikipedia and Meta are read_only (see Bot.post).
    The command line version of this script has no operator: everything is done with the tokens of the bot account.

Information can be found in Wikiportret ticket 2021021010009189 (VRT access required)
"""

import requests
import toolforge
import urllib
import time
import datetime as dt
import re  # Regex to filter the ticket number
from requests_oauthlib import OAuth1

toolforge.set_user_agent('wikiportret-uploader', email='wikiportret@wikimedia.org')


class MaxlagError(Exception):
    """
    This is a special error, specially made for when Maxlag occurs - it warns the operator of the bot.

    Only calls to the Wikidata API are expected to raise this: Commons, the Dutch Wikipedia and Meta do not run into
    maxlag. Handling a MaxlagError therefore only has to postpone the Wikidata-dependent steps (see module docstring).
    """

    def __str__(self):
        print('\n')
        print(
            'Maxlag error was spotted. The Wikimedia API is slow. Bot will be terminated, try again in a few minutes!')
        return "Maxlag error occured, bot run aborted."


# Everything that can go wrong while processing an image, with a code that is shown to the operator (and stored by
# the web interface, see Wikiportret_core_web_link), so they can understand (and often fix) the problem themselves
# 1xx: the input (file & article), 2xx: the article, 3xx: Commons, Wikidata & Meta, 4xx: the APIs, 500: anything else
# Some of these stop the processing (ProcessingError), others are only kept as a warning (Image.warn)
ERROR_MESSAGES = {
    101: 'The file does not exist on Wikimedia Commons. Check the file name (capitals and the extension count) and '
         'enter it without "File:" in front.',
    102: 'The article does not exist on the Dutch Wikipedia. Check the spelling of the title.',
    103: 'The title of the article contains characters that are not allowed in a title (such as # < > [ ] | { }).',
    104: 'The article is a disambiguation page. Enter the title of the article about the person on the image.',
    105: 'The title is a redirect. Enter the title of the article it redirects to.',
    106: 'The page is not an article (but, for example, a user page or a talk page).',
    107: 'No Wikidata item is connected to the article. Connect the article to an item on Wikidata (or create one) '
         'and try again.',
    201: 'The image is already in the article. The article was not changed.',
    202: 'The infobox of the article already contains an image. The article was not changed: check it, and replace '
         'the image manually if needed.',
    203: 'The layout of the infobox was not recognised, so the image could not be placed in it. Place the image in '
         'the article manually.',
    204: 'The article could not be edited (for example because it is protected, or an edit filter stopped the edit).',
    301: 'Adding the structured data (VRT ticket, licence) to the file on Commons failed. Check the file on Commons.',
    302: 'The licence of the file was not recognised, so it was not added to the structured data on Commons. Add it '
         'manually.',
    303: 'No VRT ticket number was found on the file page on Commons, so it was not added to the structured data.',
    304: 'Commons refused one of the edits to the file or the category. Check them on Commons.',
    305: 'Wikidata refused one of the edits to the item. Check the item on Wikidata.',
    306: 'The image could not be added to the Wikidata item.',
    307: 'The image was not found on the Wikidata item, so the date of the image was not added to it.',
    308: 'The date on the file page on Commons is not a valid date, so it was not used. Enter the correct date '
         'yourself (and fix it on Commons).',
    309: 'The edits were made, but the short links for the confirmation message could not be created.',
    401: 'Wikipedia, Commons or Wikidata could not be reached. Try again in a few minutes.',
    402: 'Wikipedia, Commons or Wikidata gave an unexpected answer. Try again in a few minutes.',
    403: 'No permission to edit (no edit token). Log in again and retry.',
    500: 'Something unexpected went wrong. Contact Daniuu, and mention the code.',
}


class ProcessingError(ValueError):
    """
    A problem that stops the processing of an image. code: see ERROR_MESSAGES, detail: what exactly went wrong (e.g.
    the answer of the API), for the log. A ValueError, so the command line interface (which catches those) shows it.
    """

    def __init__(self, code, detail=None):
        super().__init__(code, detail)
        self.code, self.detail = code, detail

    @property
    def message(self):
        return ERROR_MESSAGES.get(self.code, ERROR_MESSAGES[500])

    def __str__(self):
        return f'Error {self.code}: {self.message}' + (f' ({self.detail})' if self.detail else '')


class ImageAlreadyError(ProcessingError):
    """Raised when an attempt is made to add an image to a page that already contains one (code 201 or 202)."""


class Bot:
    """
    This class is designed to facilitate all interactions with Wikipedia
        (and to get the processing functions out of other classes)
    """
    max_edit = 12  # The maximum number of edits that a single bot can do per minute

    def __init__(self, api, m=None):
        """Constructs a bot, designed to interact with one Wikipedia"""
        self.api = api
        self.ti = []  # A list to store the time stamps of the edits in
        self._token = None  # This is a token that is handy
        self._auth = None  # The OAuth ID (this is the token that will allow the auth - store this for every bot)
        self._max = Bot.max_edit if m is None else m  # Can be changed if bot bit is granted
        self.testing = False  # By default, set all bots to write to the wiki
        self.read_only = False  # If True, post() refuses everything but purges (set for wikis that may not be edited)
        self._testfile = 'General.txt'  # File to which output is written if bot is called in test mode

    def __str__(self):
        return self.api.copy()

    # noinspection PyPep8Naming
    def verify_OAuth(self, file="Tokens_Wikiportraitbot.txt"):
        """
        This function will verify whether the OAuth-auth has been configured.
        If not, it will do the configuration.
        file: path of the token file, or the 4 values themselves (consumer token & secret, access token & secret),
        e.g. from environment variables
        """
        if self._auth is None and isinstance(file, (tuple, list)):
            self._auth = OAuth1(*file)
        elif self._auth is None:
            with open(file, 'r') as secret:
                self._auth = OAuth1(
                    *[i.strip() for i in secret][1::2])  # This is the reason why those keys should never be published

    def verify_OAuth_web(self, config, secret):  # Overloading from parent class
        # Note: self._auth is defined in the parent class
        if self._auth is not None:
            return None
        self._auth = OAuth1(config['CONSUMER_KEY'],
                            config['CONSUMER_SECRET'],
                            secret['key'],
                            secret['secret'])

    def verify_token(self):
        if self._token is None:
            self.get_token()
        elif float(time.time()) - self._token[1] > 8:
            self.get_token()  # Tokens expire after approximately 8 seconds, so generate a new one
        return self._token[0]

    def get(self, payload):
        """This function will provide functionality that does all the get requests"""
        self.verify_OAuth()
        payload['format'] = 'json'  # Set the output format to json
        return self._request(requests.get, params=payload)

    def _request(self, method, **kwargs):
        """Sends the request (requests.get or requests.post). The wiki not answering (properly) is error 401"""
        try:
            return method(self.api, auth=self._auth, **kwargs).json()
        except (requests.RequestException, ValueError) as error:  # ValueError: an error page instead of json
            raise ProcessingError(401, f'{self.api}: {error!r}') from error

    def get_token(self, t='csrf', n=0, store=True):
        """This function will get a token"""
        assert isinstance(t, str), 'Please provide a string as a token!'
        pay = {'action': 'query',
               'meta': 'tokens',
               'type': t}
        z = self.get(pay), float(time.time())
        try:
            if store is True:
                self._token = z[0]['query']['tokens'][f'{t}token'], z[1]
                return self._token[0]
            else:
                return self._token[0]  # Just return the token
        except KeyError:
            if n > 1:  # E.g. the OAuth tokens of the user were revoked or expired
                raise ProcessingError(403, f'{self.api}: {z[0].get("error")}')
            return self.get_token(t, n + 1)

    def post(self, params, no_maxlag=False):
        assert 'action' in params, 'Please provide an action'
        if self.read_only and params['action'] != 'purge':  # A purge changes no content, so it is allowed
            raise PermissionError(f'Edits on {self.api} are not allowed for this bot')

        # Additional safety loop for testing
        if self.testing is True:  # This loop is designed to prevent the bots from making accidental edits while in
            # test mode
            print('BOT called in test mode!')
            if params['action'] == 'edit':
                with open(self._testfile, 'w', encoding='utf8') as outfile:
                    outfile.write(params['text'])
            elif params['action'] == 'purge':
                print('Received a request to purge the page %s' % (params['titles']))
            elif 'claim' in params['action']:
                print('\nSetting property %s to %s\n' % (params['prop'], params['value']))
            elif 'link' in params['action']:
                print('\nSetting link to %s to value %s' % (params['linksite'], params['linktitle']))
            else:
                raise NotImplementedError(
                    'Bot called in test mode - with an action unknown to me: %s' % (params['action']))
            return {}  # Return empty dictionary - stops the function immediately

        t = float(time.time())
        self.ti = [i for i in self.ti if i >= t - 60]  # Clean this mess
        if len(self.ti) >= Bot.max_edit:  # Check this again, after doing the cleaning
            print('Going to sleep for a while')
            time.sleep(20)  # Fuck, we need to stop
            return self.post(params)  # run the function again - but: with a delay of some 60 seconds
        if 'token' not in params:  # Place this generation of the key here, to avoid having to request too many tokens
            params['token'] = self.verify_token()  # Generate a new token
        params['format'] = 'json'
        # 20261120 - maxlag issues are not desired for interactive applications
        # Allows the maxlag restriction to be bypassed, only to be used by specific pages from the web tool!
        # Arrangement for interactive tooling only - see https://w.wiki/m2sr
        if no_maxlag is not True:
            params['maxlag'] = 5  # Using the standard that's implemented in PyWikiBot
        self.ti.append(float(time.time()))
        k = self._request(requests.post, data=params)
        if 'error' in k:
            print('An error occured somewhere')  # We found an error
            if 'code' in k['error'] and 'maxlag' in k['error']['code']:
                print('Maxlag occured, please try to file the request at a later point in space and time.')
                raise MaxlagError
                # time.sleep(10)
        return k


class WikidataBot(Bot):
    def __init__(self):
        super().__init__('https://www.wikidata.org/w/api.php')
        self._testfile = 'Wikidata_output.txt'

    def post(self, params):
        """
        This function will provide functionality that does all the post requests.
        Specifically for Wikidata, posting is done through the web tool (interactive script).
        Maxlag can be bypassed!
        """
        return super().post(params, True)


class CommonsBot(Bot):
    def __init__(self):
        super().__init__('https://commons.wikimedia.org/w/api.php')
        self._testfile = 'Commons_output.txt'


class MetaBot(Bot):
    def __init__(self):
        super().__init__('https://meta.wikimedia.org/w/api.php')
        self._testfile = 'Meta_output.txt'

    def short(self, params):
        """This function can be used to create a short url (without generating a token first)"""
        params['format'] = 'json'
        return self._request(requests.post, data=params)


class NlBot(Bot):
    def __init__(self):
        super().__init__('https://nl.wikipedia.org/w/api.php')
        self._testfile = 'Nlwiki_output.txt'

    def is_dp(self, title):
        """
        Checks whether the page with given title is a disambiguation page.
        This function relies on https://www.mediawiki.org/wiki/Extension:Disambiguator
        This function uses the MediaWiki API & the "disambiguation" ppprop
        """
        if not isinstance(title, str):
            raise TypeError('Thy shall not pass non-strings to the "is_dp"-routine!')

        # Type checking done, send a request to the wiki to check whether the supplied page is a disambiguation page
        dp_get_dict = {'action': 'query',
                       'prop': 'pageprops',
                       'titles': title,
                       'ppprop': 'disambiguation'}
        dp_material = self.get(dp_get_dict)  # Get the content from the wiki

        # Now check whether the requested page is a dp
        place = dp_material.get('query', {})['pages']
        key = next(iter(place.keys()))
        return 'disambiguation' in place[key].get('pageprops', {})


# noinspection DuplicatedCode
class Image:
    """
    This class will contain the main methods that are required for the post-processing of an image from Wikiportrait
    """
    # Program some endpoints as static variables (they will be common for all objects)
    commons = "https://commons.wikimedia.org/w/api.php"
    wikidata = "https://www.wikidata.org/w/api.php"
    nlwiki = "https://nl.wikipedia.org/w/api.php"

    licenses = {'CC-BY-SA 4.0': 18199165,
                'CC-BY-SA-3.0': 14946043,
                'CC-BY-SA-2.0': 19068220,
                'CC-BY-4.0': 20007257}  # This dictionary links the relevant images to their structured data on Wikidata

    # How the category of an author is named on Commons, the most common one first (followed by the name of the author)
    # Keep in sync with WORDINGS in GUI/Wikiportret_author_list.py
    AUTHOR_WORDINGS = ('Photographs by', 'Images by', 'Photos by', 'Pictures by')

    def __init__(self, file, name):
        """
        This function will do some construction works
        ----------
        file : string
            This string should contain the name of the image that was processed.
        name : string
            This parameter contains the name of the corresponding person on nl-wiki.
        """
        self.file, self.name = file.replace('File:', '').strip(), name.strip()  # Just assign the values
        self.sum = f'Processing image of {self.name}'

        # Set a boolean indicating whether we are testing
        # If True, the bots will be programmed to make no edits
        self._testing = False

        # Store a bunch of tokens, that can be used in the further processing (and to make edits in general)
        self._commons = CommonsBot()
        self._wikidata = WikidataBot()
        self._nl = NlBot()
        self._meta = MetaBot()
        self.qid = None  # this is the Wikidata item that we want to use
        self.claims = None  # temporary storage of the claims @Wikidata
        self.mid = None  # id of the file on Wikimedia commons
        self.mc = None  # A dictionary to store the claims for the Commons item in
        self.comtext = None  # Text associated with the image on Commons (save for a couple of purposes)
        self._imagedate = None  # Set the date at which the image was taken
        self._timebirth = None  # Store the date of birth of the individual on the picture
        self._timedeath = None  # To store the time of death of the individual
        self._licence = 'CC-BY-SA 4.0'  # Use CC-BY-SA 4.0 as default value (drives properties)
        self._customcaption = None  # Allow for a manual override of the caption
        self._customcatname = None
        # Category of the author, e.g. 'Photographs by Hans Reefman'
        # None: not decided yet, so add_category looks it up on Commons. Empty string: do not add one
        self.author_category = None

        # 20260313 - add check for dates with year-only precision
        # Two booleans, False is date of birth/death is not accurate to 1 day (or None)
        self.baccurate, self.daccurate = False, False

        # If True, __call__ works with the qid & claims that are already present (e.g. loaded from the db)
        # instead of requesting them from Wikidata again
        self.reuse_claims = False

        # True if a human is following along in a terminal (command line interface) and can answer questions
        # The web interface (WebImage) sets this to False: nobody can answer there, so doubtful cases are skipped
        self.interactive = True

        # Problems that did not stop the processing (ProcessingErrors, see warn), so the operator can still be told
        self.warnings = []

        # The ImageAlreadyError (201/202) of the Dutch Wikipedia step, if there was one: it only skips the edit of the
        # article, all other steps (also the Wikidata ones) are still made. Callers use it to tell the operator
        self.already_there = None

        # For safety
        self.configure_bots_for_testing()

    def __str__(self):
        return f'Processing {self.file}, an image of {self.name}.'

    def warn(self, code, detail=None):
        """A problem (code: see ERROR_MESSAGES) that does not stop the processing: printed & kept in self.warnings"""
        warning = ProcessingError(code, detail)
        print(f'WARNING: {warning}')
        self.warnings.append(warning)

    def warn_if_refused(self, response, code):
        """Keeps a warning (code) if the API refused an edit that the processing can do without"""
        if 'error' in response:
            self.warn(code, response['error'].get('info', response['error']))
        return response

    def check_article(self):
        """
        Stops the processing (ProcessingError) if the article cannot be used: it does not exist, is a redirect, a
        disambiguation page or no article at all, or no Wikidata item is connected to it.
        """
        query = self._nl.get({'action': 'query', 'titles': self.name, 'redirects': True, 'prop': 'info|pageprops',
                              'ppprop': 'disambiguation|wikibase_item'}).get('query', {})
        page = next(iter(query.get('pages', {}).values()), None)
        if page is None:
            raise ProcessingError(402, f'No page information for {self.name!r}')
        if 'invalid' in page:
            raise ProcessingError(103, page.get('invalidreason'))
        if query.get('redirects'):
            raise ProcessingError(105, f'{self.name} redirects to {query["redirects"][0]["to"]}')
        if 'missing' in page:
            raise ProcessingError(102, self.name)
        if page.get('ns') != 0:
            raise ProcessingError(106, self.name)
        if 'disambiguation' in page.get('pageprops', {}):
            raise ProcessingError(104, self.name)
        if 'wikibase_item' not in page.get('pageprops', {}):
            raise ProcessingError(107, self.name)

    # Properties controlling the test mode of the bot
    @property
    def testing(self):
        return self._testing

    @testing.setter
    def testing(self, new):
        if isinstance(new, bool):
            self._testing = new
            print(f'Setting the test mode to {self._testing}')
            self.configure_bots_for_testing()

    # Additional method; making life handier
    def configure_bots_for_testing(self):
        """
        A method that configures all wiki-interfaces to swap into a test mode
        """
        self._commons.testing = self.testing
        self._wikidata.testing = self.testing
        self._nl.testing = self.testing
        self._meta.testing = self.testing

    # Properties to control the timestamp of the image
    # self.date was not a property in some older versions of the code
    @property
    def date(self):
        return self._imagedate

    @date.setter
    def date(self, new):
        if isinstance(new, dt.datetime):
            self._imagedate = dt.date(new.year, new.month, new.day)
        elif isinstance(new, dt.date):
            self._imagedate = new  # No need to perform the additional replacement
        elif isinstance(new, str):
            self._imagedate = dt.date.fromisoformat(new)
        else:
            raise TypeError('Dates must be valid datetimes!')

    @date.deleter
    def date(self):
        self._imagedate = None

    # Properties to deal with the time of death
    @property
    def death(self):
        return self._timedeath

    @death.setter
    def death(self, new):
        if isinstance(new, (dt.datetime, dt.date)):
            self._timedeath = new

    @death.deleter
    def death(self):
        self._timedeath = None

    # Properties for dealing with the birth date of the subject
    @property
    def birth(self):
        return self._timebirth

    @birth.setter
    def birth(self, new):
        if isinstance(new, (dt.datetime, dt.date)):
            self._timebirth = new

    @birth.deleter
    def birth(self):
        self._timebirth = None

    # We need some additional stuff, specifically for the Flask session
    @property
    def date_for_session(self):
        if self.date is not None:
            return self.date.date().isoformat()

    @property
    def bd_for_session(self):
        if self.birth is not None:
            return self.birth.date().isoformat()

    @property
    def dd_for_session(self):
        if self.death is not None:
            return self.death.date().isoformat()

    # Properties dealing with the license under which the image is released
    # Default licence is CC-BY-SA 4.0
    @property
    def licence(self):
        return self._licence

    @licence.setter
    def licence(self, new):
        if isinstance(new, str):
            self._licence = new

    @licence.deleter
    def licence(self):
        self._licence = 'CC-BY-SA 4.0'  # Reset the default licence

    # Property to simplify dealing with captions
    @property
    def caption(self):
        if self._customcaption is None:
            return self.generate_caption()
        return self._customcaption

    @caption.setter
    def caption(self, new):
        if isinstance(new, str):
            self._customcaption = new
        elif new is None:
            self._customcaption = None

    @caption.deleter
    def caption(self):
        self._customcaption = None

    # Properties to make it easier to deal with the category on Commons
    @property
    def catname(self):
        if self._customcatname is None:
            return self.name
        return self._customcatname

    @catname.setter
    def catname(self, new):
        if isinstance(new, str):
            self._customcatname = new

    @catname.deleter
    def catname(self):
        self._customcatname = None

    @property
    def author(self):
        """
        The author according to the file page on Commons (comtext, no request is made), None if not found.
        Only the name: links to (other) wikis and websites are removed
        """
        match = re.search(r'^[^\S\n]*\|\s*Author[^\S\n]*=[^\S\n]*(\S.*?)[^\S\n]*$', self.comtext or '',
                          re.MULTILINE | re.IGNORECASE)
        if match is None:
            return None
        name = re.sub(r'\[\[(?:[^]|]*\|)?([^]|]*)]]', r'\1', match.group(1))  # [[:nl:Name|Name]] -> Name
        return re.sub(r'\[?https?://\S+', '', name).strip(' ,/[]') or None

    def find_author_category(self):
        """
        Ask Commons whether the author has their own category with files (one request for all AUTHOR_WORDINGS).
        Returns its name, '' if there is none
        """
        if self.author is None:
            return ''
        categories = [f'{wording} {self.author}' for wording in self.AUTHOR_WORDINGS]
        response = self._commons.get({'action': 'query',
                                      'prop': 'categoryinfo',
                                      'titles': '|'.join(f'Category:{category}' for category in categories)})
        with_files = {page.get('title') for page in response.get('query', {}).get('pages', {}).values()
                      if page.get('categoryinfo', {}).get('files')  # Excludes subcats
                      and 'missing' not in page}  # A red link can contain files too, but is no existing category
        return next((category for category in categories if f'Category:{category}' in with_files), '')

    # Do a first task - make the category on commons
    def make_cat(self):
        """This function will, when triggered, generate an empty category on Wikimedia Commons."""
        content = r'{{Wikidata Infobox}}'  # Only call this method if there is a valid Wikidata item!
        pars = {'action': 'edit',
                'title': f'Category:{self.catname}',
                'text': content,
                'summary': self.sum,
                'createonly': True,
                'bot': True}
        return self._commons.post(pars)

    # Second task - go to Wikidata and modify somethings there
    # First get the number of the item on Wikidata and the associated claims
    def ini_wikidata(self):
        """this function will generate the item number and gets the claims connected to that item"""
        # first, get the initial json from the API ()
        pars = {'action': 'wbgetentities',
                'titles': self.name,
                'sites': 'nlwiki',
                'props': 'claims'}
        response = self._wikidata.get(pars)
        if 'entities' not in response:
            raise ProcessingError(402, f'Wikidata: {response.get("error")}')
        qid = next(iter(response['entities']))
        if qid.startswith('-'):  # '-1': no item for this article
            raise ProcessingError(107, self.name)
        self.qid = qid
        self.claims = response['entities'][qid].get('claims', {})

        # Extraction of P569 & P570 to occur through other methods (call them by default)
        self.date_deceased()
        self.date_born()
        return self.qid, self.claims

    def interwiki(self):
        """This function will set the interwikilink to Commons at Wikidata"""
        if self.claims is None or self.qid is None:
            self.ini_wikidata()  # the Wikidata interface should first be  called to see what's already present
        # Begin to initialize the dictionary that will do the job
        iwd = {'action': 'wbsetsitelink',
               'id': self.qid,
               'bot': True,
               'summary': self.sum,
               'linksite': 'commonswiki',
               'linktitle': f'Category:{self.catname}'}
        return self.warn_if_refused(self._wikidata.post(iwd), 305)

    def set_image(self):
        """This function will modify the P18-property of the selected item (which inserts the image at commons)"""
        if self.claims is None or self.qid is None:
            self.ini_wikidata()
        for i in self.claims.get('P18', ()):
            print('Watch out, there are already images present! Please check this!')
            j = i['mainsnak']['datavalue']['value']
            if j == self.file:
                return j  # It is already in there, stop the frunction
        # Continue with the setting of the new claim
        p18d = {'action': 'wbcreateclaim',
                'property': 'P18',
                'snaktype': 'value',
                'bot': True,
                'summary': self.sum,
                'entity': self.qid,
                'value': f'"{self.file}"'}
        k = self._wikidata.post(p18d)
        if 'error' in k:
            raise ProcessingError(306, k['error'].get('info', k['error']))
        if 'claim' in k:  # Not in test mode
            self.claims['P18'] = self.claims.get('P18', []) + [k['claim']]
        return k

    def commons_cat(self):
        """This function will set the Commons category of the subject (P373)"""
        if self.claims is None or self.qid is None:
            self.ini_wikidata()
        for i in self.claims.get('P373', ()):
            j = i['mainsnak']['datavalue']['value']
            if j == self.catname:
                return j  # It is already in there, stop the function
        p18d = {'action': 'wbcreateclaim',
                'property': 'P373',
                'snaktype': 'value',
                'bot': True,
                'summary': self.sum,
                'entity': self.qid,
                'value': f'"{self.catname}"'}  # Set a new P373 claim
        return self.warn_if_refused(self._wikidata.post(p18d), 305)

    def purge(self):
        """This function will purge the cache of the corresponding page on Commons and the Wikidata-item"""
        print('I am starting with purging the cache of the file on Commons.')
        purgedic = {'action': 'purge',
                    'titles': f'Category:{self.catname}',
                    'forcelinkupdate': True,
                    'forcerecursivelinkupdate': True}
        self._commons.post(purgedic)
        p2d = purgedic.copy()
        p3d = purgedic.copy()  # Also do the Dutch Wikipedia
        p3d['titles'] = self.name
        # 20260929 - Wikidata is more prone to maxlag / API overload
        print('Preparing to empty the cache on the Dutch Wikipedia')
        self._nl.post(p3d)
        print('Clearing the cache on Wikidata now.')  # Preparing to go to Wikidata
        p2d['titles'] = self.qid
        # 20261120 - disabling purging Wikidata cache for now
        # Wikidata has been really lagged lately ==> solving issue
        # self._wikidata.post(p2d)

    # Generate a shortened URL to the image on Commons
    def short_url_commons(self):
        """This function will generate a shortened url for the image"""
        url = 'https://' + urllib.parse.quote(
            f'commons.wikimedia.org/wiki/File:{self.file}')  # https:// added in front of the parser
        z = self._meta.short({'action': 'shortenurl',
                              'url': url})
        if 'shortenurl' not in z:
            raise ProcessingError(309, f'Commons: {z.get("error")}')
        return z['shortenurl']['shorturl']

    def short_url_nlwiki(self):
        """This function will generate a shortened url for the article on nlwiki"""
        url = 'https://' + urllib.parse.quote(
            f'nl.wikipedia.org/wiki/{self.name}')  # https:// added in front of the parser
        z = self._meta.short({'action': 'shortenurl',
                              'url': url})
        if 'shortenurl' not in z:
            raise ProcessingError(309, f'Wikipedia: {z.get("error")}')
        return z['shortenurl']['shorturl']

    def short_urls(self):
        return self.short_url_commons(), self.short_url_nlwiki()

    def date_deceased(self):
        """
        This function checks when a person passed away (if the Wikidata property is set like that).
        returns: Datetime timestamp containing the date at which the person passed away
        """
        if self.death is not None:
            return self.death  # No need to check this twice
        # 20261024 - avoid recursion errors!
        if self.claims is None:  # Not loaded yet (an item without any statements has {} and must not reload forever)
            self.ini_wikidata()
        claim = self.claims.get('P570')  # Returns none if no such claim is present
        if claim is not None:  # Make it return None otherwise
            for i in claim:
                if 'mainsnak' in i:
                    try:
                        main = i['mainsnak']['datavalue']['value']['time']
                        # 20260313 - HACKATHON: add support for dates with year-only precision
                        # 20260313 - HACKATHON: fix discrepancy between birth & death dates methods
                        if '00-00T' in main:
                            self._timedeath = dt.datetime(year=int(main.split('-')[0][1:]),
                                                          month=12,
                                                          day=31)
                        elif '-00T' in main:
                            self._timedeath = dt.datetime(year=int(main.split('-')[0][1:]),
                                                          month=int(main.split('-')[1][1:]),
                                                          day=28)
                        else:
                            self._timedeath = dt.datetime.strptime(main, "+%Y-%m-%dT%H:%M:%SZ").replace(hour=0,
                                                                                                        minute=0,
                                                                                                        second=0)
                            self.daccurate = True  # Sufficient accuracy (hackathon 20260313)
                        return self._timedeath
                    except ValueError:
                        print(f"Parsing of date string {i['mainsnak']['datavalue']['value']['time']} failed!")

    def date_born(self):
        """
        This function checks when a person was born (if the Wikidata property P569 is set like that).
        returns: Datetime timestamp containing the date at which the person passed away
        """
        if self.birth is not None:
            return self.birth  # No need to check this twice
        # 20261024 - mini hackathon: what if an item has empty statements?
        # Bugfix required!
        if self.claims is None:  # Not loaded yet (an item without any statements has {} and must not reload forever)
            self.ini_wikidata()
        claim = self.claims.get('P569')  # Returns none if no such claim is present
        if claim is not None:  # Make it return None otherwise
            for i in claim:
                if 'mainsnak' in i:
                    try:
                        main = i['mainsnak']['datavalue']['value']['time']
                        # 20260313 - Hackathon: add support for dates with year-only precision
                        if '00-00T' in main:
                            self._timebirth = dt.datetime(year=int(main.split('-')[0][1:]),
                                                          month=1,
                                                          day=1)
                        elif '-00T' in main:
                            # 20260313 - for checking only, so arbitrary date can be set
                            self._timebirth = dt.datetime(year=int(main.split('-')[0][1:]),
                                                          month=int(main.split('-')[1][1:]),
                                                          day=1)
                        else:
                            self._timebirth = dt.datetime.strptime(main,
                                                                   "+%Y-%m-%dT%H:%M:%SZ").replace(hour=0,
                                                                                                  minute=0,
                                                                                                  second=0)
                            self.baccurate = True  # 20260313 - date of birth is accurate to 1 day
                        return self._timebirth
                    except ValueError:
                        print(f"Parsing of date string {i['mainsnak']['datavalue']['value']['time']} failed!")

    def check_person_alive(self, date=None):
        """
        Method checks whether a person was alive at the given point in time
        The main goal of this method is to prevent timestamps to be added to images after the time of death of a person
        returns: boolean indicating whether the person was alive at the indicated date
        """
        if date is None:  # If no explicit value is passed, get the class
            date = self.date
        if self.death is not None and date > self.death:
            return False
        if self.birth is not None and date < self.birth:
            return False  # Obviously, person was not alive at this point...
        return True

    def get_date_from_commons_text(self):
        # To do (20260314 HACKATHON): check this one
        # Checked 20260405
        """Scans the source code of the file page on Commons to determine the date at which the image was made"""
        if self.date is None:
            if self.comtext is None:
                self.get_commons_text()
            # 20260409: updated regex to fix exceptions being thrown by weird date formats
            date_regex = r'\|\s*[Dd]ate\s*=\s*\d{4}\s*-\s*\d{1,2}\s*-\s*\d{1,2}\b'
            date_match = re.search(date_regex, self.comtext)
            if date_match is not None:
                date_found = self.comtext[date_match.start():date_match.end()]
                # 20260926 - adding new method to fix date in Commons automatically
                date_found_processed = date_found.strip().lower().replace(' ', '').replace('|date=', '')
                y, m, d = date_found_processed.split('-')
                try:
                    self.date = dt.date(int(y), int(m), int(d))
                except ValueError:  # E.g. 2020-02-30: the date stays empty, so the operator can enter it
                    self.warn(308, date_found.strip())
                    return None
                self.fix_commons_date_format(date_found)
                return self.date
            # 20260409: common issue with Wikiportret: date passed in DD-MM-YYYY format
            # Until mitigation is in place, also parse that format
            date_regex = r'\|\s*[Dd]ate\s*=\s*\d{1,2}\s*-\s*\d{1,2}\s*-\s*\d{4}\b'
            date_match = re.search(date_regex, self.comtext)
            if date_match is not None:
                date_found = self.comtext[date_match.start():date_match.end()]
                # 20260926 - adding new method to fix date in Commons automatically
                date_found_processed = date_found.strip().lower().replace(' ', '').replace('|date=', '')
                d, m, y = date_found_processed.split('-')
                try:
                    self.date = dt.date(int(y), int(m), int(d))
                except ValueError:
                    self.warn(308, date_found.strip())
                    return None
                self.fix_commons_date_format(date_found)
                return self.date

    def fix_commons_date_format(self, old_date_text):
        # 20260926 - Vibe coded
        """
        Replaces a non-standard Commons date field with a properly
        formatted YYYY-MM-DD date field.

        Parameters
        ----------
        old_date_text : str
            The exact text matched by the regex that was used to detect
            the malformed date field.
        """

        if self.date is None or self.comtext is None:
            # Abort the method
            return None

        new_date_text = f'|date={self.date.year:d}-{self.date.month:02d}-{self.date.day:02d}'
        new_text = self.comtext.replace(old_date_text, new_date_text, 1)

        if new_text == self.comtext:
            return None

        editdic = {
            'action': 'edit',
            'title': f'File:{self.file}',
            'text': new_text,
            'summary': f'{self.sum}: fixing date format',
            'bot': True,
            'nocreate': True
        }

        result = self._commons.post(editdic)
        if 'error' in result:
            return None

        # Keep local cache synchronized
        self.comtext = new_text

        return result

    def get_image_date(self):
        """
        Grabs the point in time at which the image was generated.
        Returns: the point in time at which the image was generated.
        """
        self.get_date_from_commons_text()
        if self.date is None:
            z = self._commons.get({'action': 'query',
                                   'titles': f'File:{self.file}',
                                   'prop': 'imageinfo',
                                   'iiprop': 'commonmetadata'})
            # No (readable) metadata is no error: the date simply stays empty, the operator can still enter it
            page = next(iter(z.get('query', {}).get('pages', {}).values()), {})
            q = (page.get('imageinfo') or [{}])[0].get('commonmetadata') or []
            t = [i['value'] for i in q if 'datetime' in i['name'].lower().strip()]
            d = sorted((i for i in t if isinstance(i, str) and i.count(':') == 4))  # Filter the correct format
            if not d:  # We got an empty list, no valid dates were passed
                return None  # Abort the execution of the function
            try:
                self.date = dt.datetime.strptime(d[0], "%Y:%m:%d %H:%M:%S").replace(hour=0, minute=0,
                                                                                    second=0)  # Remove the precise timestamp
            except ValueError:
                print(f'The date in the metadata of the file ({d[0]!r}) could not be read')
                return None
        return self.date

    def date_meta(self, manual_value=None):
        """This function will get the date at which the file was taken from Commons and adds it as a qualifier."""
        if manual_value is not None and isinstance(manual_value, dt.datetime):
            self.date = manual_value  # Facilitate manual override of the date
        elif self.date is None:
            self.get_image_date()
        if self.date is not None:
            # Previous versions of the code removed the hours, minutes, seconds...
            # New code: does this whenever self.date is being set
            # New code also removes obsolete type check

            # This part of the code: adds the date as a qualifier to the image
            # The code must first figure out where the image is being stored first
            cl = self.claims.get('P18') or []  # We can get this one
            idc = None  # Style thingy - define variable & raise error later if not set
            for i in cl:
                if i.get('mainsnak', {}).get('datavalue', {}).get('value') == self.file:
                    idc = i['id']
                    break  # Stop the iterations - we found what we needed to find
            if idc is None:  # Bit difficult to set a qualifier if the image is not yet set (the last step anyway)
                self.warn(307, self.qid)
                return None
            if 'P585' not in i.get('qualifiers', ()):  # Code should only be executed if this hasn't been specified yet
                deceased = self.date_deceased()
                if deceased is not None and self.check_person_alive():
                    print(
                        'The metadata are likely corrupt, so I will not add a date past the date at which the subject '
                        'died.')
                    return None  # Return None to abort this function
                # 20261120 - Wikidata only accepts dt.datetime.isoformat() as input, so ensuring proper type is used!
                if not isinstance(self.date, dt.datetime):
                    temp_date = dt.datetime(year=self.date.year, month=self.date.month, day=self.date.day)
                else:
                    temp_date = self.date
                val = (f'"time": "+{temp_date.isoformat()}Z", "timezone": 0, "before": 0, "after": 0, "precision": 11, '
                       f'"calendarmodel": "http://www.wikidata.org/entity/Q1985727"')
                n = {'action': 'wbsetqualifier',
                     'claim': idc,
                     'value': '{' + val + '}',
                     'snaktype': 'value',
                     'property': 'P585',
                     'summary': self.sum,
                     'bot': True}
                self.warn_if_refused(self._wikidata.post(n), 305)
                del temp_date  # Cleaning up unused variable
        else:
            print('Could not find a useful date')

    def get_commons_claims(self):
        """This function will get the claims on Commons (and content of the page)"""
        response = self._commons.get({'action': 'wbgetentities',
                                      'props': 'claims',
                                      'sites': 'commonswiki',
                                      'titles': f'File:{self.file}'})
        if 'entities' not in response:
            raise ProcessingError(402, f'Commons: {response.get("error")}')
        temp = response['entities']
        # '-1': there is no such file. (A file without structured data does have an id, it is only marked 'missing')
        if next(iter(temp)).startswith('-'):
            raise ProcessingError(101, f'File:{self.file}')
        self.mid = next(iter(temp))
        self.mc = next(iter(temp.values())).get('statements', {})  # 20260101: change default value to dict
        # 20260313 - HACKATHON - bugfix: sometimes, no structured data on Commons, avoiding TypeErrors
        if not isinstance(self.mc, dict):
            self.mc = {}  # Data is completely missing, same as if it were there and empty

    def get_commons_text(self, force_update=False):
        """This function will get the content of the file page on Commons"""
        if self.comtext is None or force_update is True:
            response = self._commons.get({'action': 'parse',
                                          'page': f'File:{self.file}',
                                          'prop': 'wikitext'})
            if 'parse' not in response:  # 'missingtitle': no file page with this name
                error = response.get('error', {})
                raise ProcessingError(101 if error.get('code') == 'missingtitle' else 402, f'File:{self.file}: {error}')
            self.comtext = response['parse']['wikitext']['*']
        return self.comtext  # Store this one as a variable of the class, will be more pratical

    def ticket(self, action=True):
        """
        This function will add the ticket number (from the Wikiportrait template) as P6305 on Commons
        """
        # First, check whether the number has already been set or not
        if self.mc is None:
            self.get_commons_claims()
        if self.mc.get('P6305') is None:  # the property still has to be set
            if self.comtext is None:
                self.get_commons_text()
            tick = re.findall(r'(\{\{wikiportrait2\|\d{16})', self.comtext)
            if not tick:
                tick = re.findall(r'(\{\{PermissionTicket\|id=\d{16})', self.comtext)
            if not tick:
                print("I could not find a valid ticket number, will skip this for now.")
                if action is True:  # Only while processing (ticket_number of the web interface also comes here)
                    self.warn(303, f'File:{self.file}')
                return None  # No match found, just emptying this one
            num = tick[0].replace('{', '').replace('}', '').replace('wikiportrait2|', '').replace(
                'PermissionTicket|id=', '')
            if not num.strip().isdigit():
                print('Something went wrong, the obtained Ticket number is not an integer, so skipping.')
                return None
            td = {'action': 'wbcreateclaim',
                  'snaktype': 'value',
                  'entity': self.mid,
                  'property': 'P6305',
                  'value': f'"{num}"',
                  'summary': self.sum,
                  'bot': True}
            if action is True:
                self.warn_if_refused(self._commons.post(td), 304)
            return num
        else:
            print('The ticket number is already added as a claim.')
            return self.mc.get('P6305')

    def get_licence_for_image(self):
        if self.mc is None:
            self.get_commons_claims()  # Set the claims using the previously defined function

        # First, do the P275 thingy
        lic = None
        if self.mc.get('P275') is None:
            if self.comtext is None:
                self.get_commons_text()
            k = re.findall(r'PERMISSION=\s?\S+ [\d.]+',
                           self.comtext.upper())  # Filter the permission rule (using regex)
            if k:  # Nothing found: None is returned (and the default licence is NOT assumed)
                lic = sorted((i for i in k if i), key=lambda t: len(t))[-1].replace('PERMISSION', '').replace('=',
                                                                                                              '').strip()
        if lic is None:
            return None
        self.licence = lic
        return self.licence

    def set_licence_properties(self):
        """This function will set the copyright related structured data (P275 and P6216)"""
        if self.mc.get('P275') is None:
            found = self.get_licence_for_image()  # Get the licence for the image
            # Previous versions of the code had the licence incorporated here
            # lic = 'CC-BY-SA 4.0'
            licq = Image.licenses.get(found)
            if licq is not None:  # We found an item for Wikidata that can be connected to this one
                val = f'"entity-type": "item", "numeric-id": {licq},"id": "Q{licq}"'
                dic = {'action': 'wbcreateclaim',
                       'summary': self.sum,
                       'property': 'P275',
                       'bot': True,
                       'entity': self.mid,
                       'snaktype': 'value',
                       'value': '{' + val + '}'}
                self.warn_if_refused(self._commons.post(dic), 304)
                print('Copyright license (P275) has been set.')
                del dic  # Removing to avoid all kind of conflicts
            else:
                print('Could not find a license')
                self.warn(302, found)  # None: no PERMISSION= on the file page, otherwise a licence we do not know
                return None  # No licence found
        else:
            print('P275 was already set')

        # Now set the second claim
        if self.mc.get('P6216') is None:
            if self.comtext is None:
                self.get_commons_text()
            if re.search(r'\bpd\b|public domain', self.comtext.lower()):
                print('I found a potential indication that the file could be in the public domain!')
                if not self.interactive:
                    # No questions can be asked in the web service: when in doubt, leave P6216 for a human to set
                    print('Not setting P6216')
                    return None
                a = input('\nIs this an incorrect indication? [y/n] ').lower().strip()
                if a == 'n':
                    print('Terminating the process of P6216 setting')
                    return None
            val = '"entity-type": "item", "numeric-id": 50423863,"id": "Q50423863"'
            dic = {'action': 'wbcreateclaim',
                   'summary': self.sum,
                   'property': 'P6216',
                   'bot': True,
                   'entity': self.mid,
                   'snaktype': 'value',
                   'value': '{' + val + '}'}
            self.warn_if_refused(self._commons.post(dic), 304)
            print("Copyright status (P6216) is set.")
        else:
            print('The copyright status was already present')

    def add_category(self):
        """This function will append the category generated before if it is not yet in the Commons datasheet"""
        if self.comtext is None:
            self.get_commons_text()
        categories = [self.catname]

        # 20260926 - also check if the author has their own category (example: Photographs by Hans Reefman)
        # Only asked to Commons if it is not known yet (the web interface normally knows it, see WebImage)
        if self.author_category is not None:
            categories.append(self.author_category)
        elif f'[[Category:{self.catname}]]' not in self.comtext:
            categories.append(self.find_author_category())

        cat = '\n'.join(link for link in (f'[[Category:{name}]]' for name in categories if name)
                        if link not in self.comtext)
        if not cat:
            print('The category was already in the text')
            return None

        dic = {'action': 'edit',
               'bot': True,
               'title': f'File:{self.file}',
               'summary': f'{self.sum}: adding correct category',
               'nocreate': True,
               'appendtext': '\n' * (not self.comtext.endswith('\n')) + cat + '\n'}
        if 'error' in self.warn_if_refused(self._commons.post(dic), 304):
            return None  # The category is not on the page, so the text below must not say it is
        # 20260926 - obviously, internal bookkeeping needs to be updated as well
        self.comtext += '\n' * (not self.comtext.endswith('\n')) + cat + '\n'
        print('Category has been added.')

    def depicts(self):
        """This function adds a P180-statement to the file on Commons"""
        if self.mc is None:
            self.get_commons_claims()
        if self.qid is None:
            self.ini_wikidata()
        if self.mc.get('P180') is None:
            val = f'"entity-type": "item", "numeric-id": {self.qid[1:]},"id": "{self.qid}"'
            dic = {'action': 'wbcreateclaim',
                   'summary': f'{self.sum}, upload via #Wikiportret',
                   'property': 'P180',
                   'bot': True,
                   'entity': self.mid,
                   'snaktype': 'value',
                   'value': '{' + val + '}'}
            self.warn_if_refused(self._commons.post(dic), 304)
        else:
            print('Property P180 already present')

    def generate_confirmation(self, shorts=None):
        """This function can be used to generate a standard response for the uploader"""
        commonslink, nllink = shorts if shorts is not None else self.short_urls()
        lines = (
            f"Hartelijk dank voor het vrijgeven van uw afbeelding. Ik heb de afbeelding in de centrale mediadatabase van Wikimedia (Wikimedia Commons) geplaatst. U kunt de afbeelding hier bekijken: {commonslink} .",
            f"Daarnaast heb ik de afbeelding in dit artikel geplaatst op de Nederlandstalige Wikipedia: {nllink} .",
            "Dank voor de donatie van deze afbeelding!")
        # The lines are prepared, now clearly print it
        return '\n\n'.join(lines)  # Returns the string itself. The final printing stuff is done in the interface

    def generate_caption(self):
        """Generates a caption to be added to the article with the image"""
        # Important case: date was filed
        if self.date is not None:
            return f'{self.name} in {self.date.year}'
        return self.name

    def add_image_to_article(self):
        # noinspection DuplicatedCode
        """This function is designed to add the image to the article in an automated fashion"""
        # Get the current Wikitext
        parsedic = {'action': 'parse',
                    'page': self.name,
                    'prop': 'wikitext'}
        response = self._nl.get(parsedic)
        if 'parse' not in response:  # 'missingtitle': the article was removed (or renamed) in the meantime
            error = response.get('error', {})
            raise ProcessingError(102 if error.get('code') == 'missingtitle' else 402, f'{self.name}: {error}')
        content = response['parse']['wikitext']['*']  # The wikitext of the page (split into the various lines)

        low = content.lower()  # Store once to reduce computation time

        if '#redirect' in low or '#doorverwijzing' in low:
            print('\nYOU REQUESTED TO A REDIRECT PAGE - ABORTING - PLEASE REVIEW THIS MANUALLY')
            raise ProcessingError(105, self.name)  # Used to stop silently, as if the image was placed

        # Check whether an infobox is present on the article (and get the rule with the image)
        if self.file in content:
            print('\n\nERROR: Image was already on the page, please verify this!\n\n')
            # 20260926 - add custom exception for our beloved bot
            raise ImageAlreadyError(201, f'File:{self.file} is already present on page "{self.name}".')
            # return None  # File is already on the page, abort the run
        if '{{infobox' in low:  # If possible, we would like to place the image in an infobox
            # An infobox has been detected, initiate process of finding the place where the infobox
            pattern1 = r'\|\s*afbeelding\s*=[^\|]+'  # Regex pattern to find out where the image is located
            image_match = re.search(pattern1, low)

            pattern2 = r'\{{2}infobox[^|]+\}{2}'
            infobox_no_par_match = re.search(pattern2, low)

            # Second part: add the image to the text of the article (step only needed if an infobox is present, other case can be handled straight away)
            if image_match is not None:
                # Case in which an infobox is present (so, some post-processing steps needed)
                line = content[image_match.start():image_match.end()]
                if len(line.strip().replace(' ',
                                            '')) > 12:  # length of the line > len(|afbeelding=), there is already an image there
                    print('\n\nERROR: There was already an image in the infobox. Please check this!\n\n')
                    # 20260926 - raise a custom exception if an image is already present
                    raise ImageAlreadyError(202, f'The infobox on "{self.name}" has: {line.strip()}')
                    # return None  # Abort the run

                # Continue with the completion
                content = content.replace(line, line.rstrip() + f' {self.file}\n')

                # Next step: add caption to the infobox
                caploc = re.search(r'\|\s*(bij|onder)schrift\s*=[^|]+',
                                   content.lower())  # find where caption should be inserted - DO NOT REUSE LOW SINCE CHANGES WERE MADE
                if caploc is not None:
                    check_caption = content[caploc.start():caploc.end()].rstrip().split('=')
                    if len(check_caption) == 1 or not check_caption[1]:
                        capline = content[caploc.start():caploc.end()]
                        content = content.replace(capline, capline.rstrip() + f' {self.generate_caption()}\n')
                    else:
                        # There is already a caption present, there's no need to add something new
                        print('\nWARNING: there was already a caption present!\n')
            elif infobox_no_par_match is not None:
                # Scenario: there is an infobox, but it was not given any parameters
                # This is one of the scenario's in which the bot typically malfunctions
                # Whenever this happens, add the image & caption as separate
                # To spot this kind of scenario's a regex is used to detect syntax {{infobox X}}
                print('WARNING: the infobox only contained no parameters!')
                to_change = content[infobox_no_par_match.start():infobox_no_par_match.end()]
                add_text = f'| afbeelding= {self.file}' + r'}}'
                content = content.replace(to_change, to_change[:-2] + add_text)
            else:
                # Case: there is an infobox, but we don't have the Image parameter present - we need to add it ourselves
                # Determine the precise location of the infobox (and where we need to insert the image)
                append_location = re.search(r'\{\{infobox[^|]*', low).end()
                # Determine the number of spaces that must be inserted to get a nice lay-out of the infobox
                next_par = re.match(r'\|[^=]+', low[append_location:])
                if next_par is None:  # The infobox does not start with a parameter as expected
                    raise ProcessingError(203, content[append_location:append_location + 50].strip())
                spaces = next_par.end() - next_par.start() - 12  # The number of additional spaces that we must insert
                # Determine what text we should add
                add_text = f'| afbeelding{" " * spaces}= {self.file}' + '\n' * (low[append_location - 1] == '\n')
                content = content[:append_location] + add_text + content[append_location:]
                print("\nEr ontbraken enkele parameters in de infobox, CHECK DE EDITS VAN DE BOT!")

        # Third part: no infobox is present - just prepend the new image
        else:
            content = f'[[File:{self.file}|thumb|{self.generate_caption()}]]\n' + content

        # Remove template asking for a photo
        for i in ('fotogewenst', 'verzoek om afbeelding', 'afbeelding gewenst'):
            loc = re.search('{{%s}}' % (i.lower()), content.lower())
            if loc is not None:
                content = content.replace(content[loc.start():loc.end() + 1], '').strip()

        # Fourth part: post new content on the wiki (bot edit)
        editdic = {'action': 'edit',
                   'title': self.name,
                   'text': content,
                   'notminor': True,
                   'bot': False,
                   'nocreate': True,
                   'summary': '+Upload via #Wikiportret'}
        response = self._nl.post(editdic)
        if 'error' in response:  # E.g. a protected page, or an edit filter: the image is NOT in the article
            raise ProcessingError(204, response['error'].get('info', response['error']))

        # Some cleaning, save the garbage collector some work
        del content, low

    def is_dp(self):
        return self._nl.is_dp(self.name)

    # Method to be used by the future interface
    # This method just parses the data that are needed for future inputs
    # The method will not yet do anything
    def prepare_information(self, test=False):
        # Make sure the bot is in test mode whenever it's needed
        self.testing = test

        # First: check whether the article can be used (disambiguation page, redirect, ...)
        # First things first (addition 2024-03-22)
        # If not, a ProcessingError is raised
        self.check_article()

        print('Getting the information (starting with Commons)')
        self.get_commons_claims()
        self.get_commons_text()

        print('Now getting the information from Wikidata')
        self.ini_wikidata()

        print('Getting information on when the image was generated')
        self.get_image_date()

    def prepare_image_data(self):
        # More or less the same as prepare_information, but always in test mode (used by the web interface)
        self.testing = True  # This is a safety measure to present
        # First, check whether the article can be used (disambiguation page, redirect, ...)
        self.check_article()
        # Vamos!
        # 20261024 - no threads anymore: an error raised in a thread never reached the caller (so it was not reported
        # to the operator, and the processing went on with missing data)
        self.get_commons_claims()
        self.get_commons_text()

        # Wikidata
        self.ini_wikidata()

        self.get_image_date()

        return True

    def operator_steps(self, commons_perm=True, data_connect=True, nlwiki=True):
        """
        Phase 1 of a job: all edits on Commons and the Dutch Wikipedia, except the category.
        These are always made by the operator, during the first attempt. They need no Wikidata call (the qid is
        already known when the job comes from the web interface), so they are never postponed by maxlag.
        Arguments: see __call__.
        """
        # First things first (addition 2024-03-22)
        # Check whether the article can be used (disambiguation page, redirect, ...): if not, a ProcessingError is raised
        self.check_article()

        print('I will now process the image on Commons')

        # Properties that should be set on Commons
        print(
            "I'll initialize the interface for Commons (getting the claims already present and the page of the file).")
        # Perform these tasks at all time (outside the try below: without the file, nothing else makes sense)
        self.get_commons_claims()
        self.get_commons_text()
        try:
            if commons_perm is True:  # Only perform this task when requested
                print('I will now add the P6305 property to the file on Commons - the VRT-ticket number')
                self.ticket()
                print('Now adding other information on copyright (P275/P6216)')
                self.set_licence_properties()
        except Exception as error:  # The structured data is not needed for the rest: go on, but tell the operator
            print('Something went wrong while processing the stuff for Commons.')
            self.warn(301, str(error) if isinstance(error, ProcessingError) else repr(error))

        # Add image to the Dutch Wikipedia (manually, to trigger watchlists)
        # 20260929 - repeated maxlag-related issues => swapping order of operations
        if nlwiki is True:
            print('I will now add the image to the Dutch Wikipedia.')
            try:
                self.add_image_to_article()
                print('I finished the addition. Check for eventual errors above.')
            except ImageAlreadyError as error:
                # Nothing was edited on the article. The image is on Commons already, so the other steps (also the
                # ones that depend on Wikidata) still make sense: do not stop, but remember it for the operator
                print(f'The article was not edited: {error}')
                self.already_there = error

        # Identify the depicted person on Commons (needs the qid, which the web interface loaded beforehand)
        # Without a Wikidata item, ini_wikidata raises ProcessingError 107 (check_article normally finds that earlier)
        if data_connect is True:
            print('I will now identify the person in the image, as requested.')
            print('Adding a P180-claim to Commons to list the identity of the depicted person.')
            self.depicts()
            print('I added the Wikidata item of the depicted person as P180 to the image.')

    def wikidata_steps(self, category=True, data_connect=True):
        """
        Phase 2 of a job: everything that depends on Wikidata (the Wikidata edits, and creating & adding the category
        on Commons, which is connected to Wikidata). Can raise MaxlagError, after which this phase is retried later,
        by the operator if their tokens are still stored and otherwise by the bot account.
        Without self.reuse_claims no claims are available yet, so they are requested from Wikidata first.
        Without a Wikidata item, ini_wikidata raises ProcessingError 107 (this used to be printed & ignored).
        Arguments: see __call__.
        """
        if not (self.reuse_claims and self.claims is not None and self.qid is not None):
            print('Getting claims and other data from Wikidata.')
            self.ini_wikidata()
        if category is True:  # Only perform these edits when the user commands them
            print(
                "I'm now making the category on Commons. If an error occurs, it likely means that the category "
                "already existed.")
            self.make_cat()
            print(
                'The eleventh commandment of the Lord states that we should also check whether the category is '
                'attached to the file, so doing that now')
            self.add_category()
            print('I will add the category on Commons to Wikidata.')
            self.interwiki()
            self.commons_cat()
            print('The category was placed on Commons and connected to Wikidata.')
        if data_connect is True:  # Only connect the image if ordered to do so
            print('Now continuing with the P18 property (connecting the image to the Wikidata item).')
            self.set_image()
            print('The image has been set. I will now look for a date.')
            # Doing one more Wikidata related thing, cause this needs the claims on Commons
            print('I proceed with setting the date as a qualifyer for the image.')
            self.date_meta()
            print('The identity of the depicted is now properly listed on Wikidata and Commons.')

    def __call__(self, commons_perm=True, category=True, data_connect=True, nlwiki=True, conf=False, test=False,
                 operator_steps=True):
        """This function can be used to do handle an entire request at once.
        The job is processed in two phases (see the module docstring for who makes which edit):
            1) operator_steps: Commons (except the category) and the Dutch Wikipedia. Never postponed.
            2) wikidata_steps: Wikidata and the category on Commons. Can be postponed by maxlag.
        Arguments (and their function):
            * Commons_perm: if set to True, the bot will set all permission-related properties of the file @Commons
              (phase 1: always an edit of the operator themselves, never of the bot account)
            * Category: if set to True, the bot will create and set the category on Commons AND connect it to the Wikidata item.
              (phase 2: may be finished later by the bot account if needed)
            * Data_connect: if set to True, the image will be connected to the given person's Wikidata item
              (P180 on Commons in phase 1, P18 & its date on Wikidata in phase 2).
            * Nlwiki: if set to True, the image will be placed on the Dutch Wikipedia article.
              (phase 1: always an edit of the operator themselves, never of the bot account)
            * Conf: is set to True, the confirmation for VRT will be printed explicitly.
            * Test: if set to True, the bot will be run in its test mode - so not making any edits to the wiki
            * Operator_steps: if set to False, phase 1 is skipped. Used when retrying a job after maxlag: the
              operator already completed phase 1 during the first attempt.
        """

        # Make sure the bot is set to test mode (and does not make any edits)
        self.testing = test

        if operator_steps is True:
            self.operator_steps(commons_perm, data_connect, nlwiki)
        self.wikidata_steps(category, data_connect)

        # Purge the cache on Wikidata, Commons and Wikipedia-nl
        print('OKay, I will now start to purge the cache of the various items.')
        self.purge()

        # And now, the short url as final touch
        print('I will now just generate two short url-links, which look nicer in the ticket of the customer.')
        k = self.short_urls()
        print(f'The short url for the Commons file is {k[0]}')
        print(f'The short url for the article on nlwiki is {k[1]}')
        confirmation = self.generate_confirmation(k)  # pass the short urls as arguments, reduce the amount of API calls
        print('I generated the confirmation')
        if conf is True:  # Default is False (for interaction with the other parts of the interface)
            print(confirmation)
        return self.name, k, confirmation


# Use this code to run the bot
if __name__ == '__main__':  # Do not run this code when we are using the interface
    a = Image('Lesly de Sa.JPG', "Lesly de Sa")
    a(True, True, True, True, True, False)  # Still keep the standard confirmation
    # a.ticket()
    # a.set_licence_properties()
