"""The page-status Jev question set, exported verbatim from page_status_jev.yaml v1.2 (calibrated 2026-11-24).

Do not edit the questions without re-calibrating: probabilities and the thresholds in checks.py were fitted together
(test 89.1% vs Gemini 92.0% on page-health labels, $0.098 / 1,000 pages). Bump VERSION on any change.
"""

MODEL = 'typesafe/jev-1.14-20261014'
VERSION = '1.2'
THRESHOLDS = {'dead': 0.5, 'spam': 0.7, 'match': 0.2, 'real': 0.5, 'desc': 0.3}
DEAD_OPTIONS = ('domain_parked_or_for_sale', 'business_closed_or_acquired', 'spam_or_unrelated_content', 'not_a_company', 'adult_gambling_or_illegal')
QUESTIONS = {'page_kind': {'type': 'choice',
               'instructions': {'question': 'What kind of page is `page_text`, the text scraped from the '
                                            'website at `domain`?',
                                'focus': 'Judge the page as it is now, from the text only. Ignore cookie '
                                         'banners, menus and footers when deciding whether there is real '
                                         'content. Do not judge whether the business is a good sales target; '
                                         'any industry and any country is a business_website.'},
               'criteria': {'business_website': {'what': 'A working website of an operating business or '
                                                         'practice, with real sentences about what it does, '
                                                         'sells or offers.',
                                                 'not_for': 'A page whose only text about the business is '
                                                            'its page title, menu labels or product names, '
                                                            'with the rest being menus, a logo, CSS or '
                                                            'template code; a parked or for-sale domain; a '
                                                            'closure notice.'},
                            'no_substantive_text': {'what': 'The site exists but the text has no real '
                                                            'description of the business: only navigation '
                                                            'links, a logo, a title, contact details or '
                                                            'opening hours, cookie settings, a shop cart, '
                                                            'CSS or font code, or template placeholder text.',
                                                    'not_for': 'A page with even a few real sentences '
                                                               'describing what the business does.'},
                            'error_or_block_page': {'what': 'An error or a wall instead of the site, such as '
                                                            'page not found, an access-denied or bot check, '
                                                            'an enable-JavaScript notice, or garbled '
                                                            'unreadable characters.',
                                                    'not_for': 'A real page that merely mentions an error or '
                                                               'a login.'},
                            'domain_parked_or_for_sale': {'what': 'A parked domain, a domain offered for '
                                                                  'sale, an expired-domain page, a hosting '
                                                                  'or website-builder default page, or an '
                                                                  'advertising landing page that is not the '
                                                                  'business.'},
                            'business_closed_or_acquired': {'what': 'The page says the business has closed, '
                                                                    'ceased operations or shut its doors, or '
                                                                    'that it was acquired or merged and now '
                                                                    'points to another company.',
                                                            'not_for': 'A business that merely announces new '
                                                                       'owners or a rebrand while still '
                                                                       'operating.'},
                            'spam_or_unrelated_content': {'what': 'The text is spam, injected filler or '
                                                                  'about a completely different business '
                                                                  'than the website at `domain` should be, '
                                                                  'such as a hacked site or a recycled '
                                                                  'domain.',
                                                          'not_for': 'A business whose name differs from its '
                                                                     'domain but whose page describes its '
                                                                     'own operating business.'},
                            'not_a_company': {'what': 'Not a business at all, such as a government or '
                                                      'municipal body, a tribal or community portal, a '
                                                      'personal blog, or a one-off event page.',
                                              'not_for': 'A company that serves government clients; a '
                                                         'business that also runs a blog.'},
                            'adult_gambling_or_illegal': {'what': 'Adult content, online gambling or '
                                                                  'betting, or clearly illegal goods or '
                                                                  'services.'},
                            'other': {'what': 'None of the above.'}}},
 'content_matches_domain': {'type': 'noul',
                            'instructions': {'question': 'Does `page_text` describe the same business that '
                                                         'the website at `domain` belongs to?',
                                             'focus': 'A different spelling or a brand name is still a '
                                                      'match. Only unrelated content is a mismatch.'}},
 'describes_offering': {'type': 'noul',
                        'instructions': {'question': 'Not counting the page title, menu items, headings, '
                                                     'product or service names, contact details, cookie text '
                                                     'and code, does `page_text` contain at least two full '
                                                     'sentences that describe what this business does, sells '
                                                     'or offers?',
                                         'focus': 'A list of service names under a menu is not a '
                                                  'description. Blog posts about a general topic do not '
                                                  'count unless they say what the business itself offers.'}},
 'contains_injected_spam': {'type': 'noul',
                            'instructions': {'question': 'Does `page_text` contain spam that has nothing to '
                                                         'do with the business, such as gambling or casino '
                                                         'links, replica watches, pharmacy or adult links, '
                                                         'or keyword-stuffed filler articles?',
                                             'focus': 'A business that itself sells one of these is not '
                                                      "spam; only content unrelated to the site's own "
                                                      'business counts.'}}}
