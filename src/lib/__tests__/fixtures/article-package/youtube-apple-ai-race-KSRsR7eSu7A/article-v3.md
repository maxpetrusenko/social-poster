## Apple Is Paying Google $1 Billion a Year to Borrow a Brain

### Apple rents the model from Google and bets that the phone, the context inside it, and the cost of on-device inference decide who keeps the customer.

![A hand holding a blue iPhone against a white background](assets/hero.jpg)

> Apple's Gemini deal reads as a surrender in the model race. The company is treating the model as a rented component and wagering that the phone, the personal context inside it, and the cost of running inference on hardware people already own will outweigh benchmark leadership.

*I build agents for a living, and one of them drafted this. The opinions and the edits are mine.*

On March 4, 2026, Apple put a $599 laptop on a stage in New York and sent John Ternus out to introduce it. The MacBook Neo runs an A18 Pro, the chip class Apple puts in an iPhone, and it is the cheapest new Mac the company has ever sold ([Apple](https://www.apple.com/newsroom/2026/03/say-hello-to-macbook-neo/)). Six weeks later, Apple named Ternus its next chief executive, effective September 1 ([Apple](https://www.apple.com/newsroom/2026/04/tim-cook-to-become-apple-executive-chairman-john-ternus-to-become-apple-ceo/)).

Why would the most valuable company on earth pay its biggest rival about $1 billion a year to run the most personal part of its products? Apple confirmed in January that the next generation of Siri would be built on a custom Google Gemini model, reported at 1.2 trillion parameters; Bloomberg had reported the plan in November ([CNBC](https://www.cnbc.com/2026/01/12/apple-google-ai-siri-gemini.html), [Bloomberg](https://www.bloomberg.com/news/articles/2025-11-05/apple-plans-to-use-1-2-trillion-parameter-google-gemini-model-to-power-new-siri)). The answer decides whether Apple owns the next computing platform or becomes a well-dressed reseller of someone else's intelligence.

The tension has a paper trail, and it starts with a promise Apple could not keep.

In June 2024, Apple built a campaign around a Siri that could see the screen, understand personal context, and act across apps. The features slipped, buyers sued, and in May 2026 Apple agreed to a $250 million settlement covering roughly 36 million eligible devices, $25 per device and up to $95 depending on approved claims, with no admission of wrongdoing ([Guardian](https://www.theguardian.com/technology/2026/may/05/apple-siri-ai-settlement), [AP](https://apnews.com/article/apple-iphone-siri-artificial-intelligence-ai-8613d1681d1ee9d6fb00be8e0f82c89b)). The buyers said they would not have paid full price had they known the features were missing ([AP](https://apnews.com/article/apple-iphone-siri-artificial-intelligence-ai-8613d1681d1ee9d6fb00be8e0f82c89b)).

![A source infographic labeling the first phase of Apple's AI timeline "The $250M"](assets/settlement-frame.jpg)

Set against that record, the January deal looked like a confession. Apple would pay Google for the model, put Google's intelligence inside Siri, and hope customers noticed the new features before they noticed who built them. The Verge described the two companies putting up "a united front against AI newcomers" ([The Verge](https://www.theverge.com/ai-artificial-intelligence/860989/apple-google-gemini-siri-ai-deal-what-it-means)). At its June developer conference, Apple showed the rebuilt assistant: a standalone Siri app, a custom Gemini model in Apple's cloud, and smaller Apple models handling the on-device work ([Reuters via Rappler](https://www.rappler.com/technology/apple-siri-artificial-intelligence-wwdc-2026-advancer/)). The demo answered a two-year-old promise and made the dependency concrete.

Apple has run this play before. In December 1996, the company was weeks from running out of cash when it agreed to pay $400 million for NeXT, the computer company Steve Jobs had founded after Apple pushed him out in 1985 ([Apple](http://web.archive.org/web/20020208190346/http:/product.info.apple.com/pr/press.releases/1997/q1/961220.pr.rel.next.html), [Wikipedia](https://en.wikipedia.org/wiki/NeXT)). NeXT's operating system became the foundation of Mac OS X, and Jobs came back to run Apple.

Eight months later, Microsoft invested $150 million in non-voting Apple stock, committed to shipping Office for Mac, and signed a broad patent cross-licensing agreement ([Microsoft](https://news.microsoft.com/source/1997/08/06/microsoft-and-apple-affirm-commitment-to-build-next-generation-software-for-macintosh/)). At Macworld Boston, Bill Gates appeared on a giant screen behind Jobs and the crowd booed. The money bought Apple time to finish the iMac.

The lifeline story is tidier than the deal. One reconstruction of the deal argues that the $150 million was the visible piece of a larger patent settlement, with Microsoft paying substantially more in licensing over the following years ([strategybreakdowns](https://strategybreakdowns.com/p/how-microsoft-saved-apple)). Apple still got the runway, and it still got Office.

The Gemini deal carries a similar detail. Google gave Apple "complete access" to the Gemini model inside Apple's own data centers, according to a report in The Information relayed by MacRumors, and Apple can use that access for distillation: training smaller models to handle specific tasks on the device without a connection ([MacRumors](https://www.macrumors.com/2026/03/25/apple-google-gemini-distill-models/)). The access amounts to a license to shrink a 1.2-trillion-parameter model into pieces small enough to live in a phone.

Apple described the split on its January earnings call: its own foundation models run on the device, and Gemini handles requests that need a larger model in the cloud ([MacRumors](https://www.macrumors.com/2026/01/30/apple-explains-how-gemini-powered-siri-will-work/)). An orchestrator inside Siri decides which request stays on the phone and which goes up to Apple's private cloud. Apple owns the routing layer, the hardware, and the customer relationship. Google owns the expensive part of the intelligence.

The economics explain why that split matters. Every cloud answer carries a marginal cost in compute, power, and a data center someone had to build. An answer computed on a phone Apple already sold does not add a per-query bill for the parts that run on-device. Apple says its installed base passed 2.5 billion active devices ([AppleInsider](https://appleinsider.com/articles/26/11/02/over-25-billion-active-devices-gives-apple-services-a-massive-audience)). Microsoft, Amazon, Alphabet, and Meta plan to spend about $725 billion on capital projects in 2026, up 77 percent from last year: Amazon near $200 billion, Alphabet $175 billion to $185 billion, Meta $115 billion to $135 billion, Microsoft toward $190 billion ([Yahoo Finance](https://finance.yahoo.com/sectors/technology/article/meta-microsoft-amazon-and-alphabet-are-about-to-spend-a-shocking-amount-of-money-to-dominate-the-ai-era-115359575.html), [Forbes](https://www.forbes.com/sites/jasonkirsch/2026/10/07/big-tech-will-spend-over-700-billion-on-ai-this-year-follow-the-money-not-the-hype/)). That spending only makes sense if cloud inference stays the default. Apple is betting the default moves.

The installed base also explains the services number. Apple's services segment turned in a record $31.57 billion in the September quarter, up 9.8 percent ([Apple](https://www.apple.com/newsroom/2026/11/apple-reports-fourth-quarter-results), [Variety](https://variety.com/2026/digital/news/apple-september-2026-earnings-services-revenue-hits-new-record-1236937903/)). That revenue depends on people staying inside the ecosystem, and an assistant that handles their messages, photos, and calendar is one more reason to stay.

The bet has a failure mode, and it is already visible in the product. Users and reviewers still describe Siri as slower and less capable than the frontier chatbots, even after the rebuild ([Reuters via Rappler](https://www.rappler.com/technology/apple-siri-artificial-intelligence-wwdc-2026-advancer/), [MacRumors forums](https://forums.macrumors.com/threads/unfortunately-siri-is-still-dumb-and-slow.2489608/)). If people judge an assistant by the quality of its answers, a rented brain sets a ceiling Apple does not control. Gemini improves on Google's schedule, and Apple's distillation runs behind it.

Regulation is the second version of the same risk. The deal deepens a relationship between two companies that already share a search agreement, and antitrust lawyers have argued that it is the next Microsoft-style case waiting to happen ([Bloomberg Law](https://news.bloomberglaw.com/legal-exchange-insights-and-commentary/google-apple-gemini-deal-underscores-techs-antitrust-catch-22)). The agreement fixes a distribution problem for Apple and hands antitrust enforcers a new one.

Distribution, context, and the cost of inference decide who keeps the customer. Benchmark leadership comes fourth. That ordering is why a model that is slightly worse and far cheaper to run can still win a product, and why the company that owns the interface usually keeps the relationship.

Apple's wager is that the model becomes a commodity and the device becomes the place where intelligence is spent. On that bet, $1 billion a year is cheap. It buys time to make the phone the only interface that matters, which is what the NeXT check bought in 1996.

---

Read next: [Hermes Agent: The Model Is Only Half the Product](https://medium.com/@max.petrusenko/hermes-agent-the-model-is-only-half-the-product-096c88add657)

---

*[Max Petrusenko](http://maxpetrusenko.com/links) works remotely in the software development industry and travels the world to stay in touch with the latest trends. His [Cryptobase](https://cryptobase.substack.com/) newsletter provides insightful actions that thoughtful people need to take in this fast and chaotic environment. He is also researching topics of spirituality and mysticism and brings them to the mainstream. Join people who follow him on [Medium](https://medium.com/@max.petrusenko), [X](https://twitter.com/petrusenko_max), [LinkedIn](https://www.linkedin.com/in/max-petrusenko-40574b4a), and [Substack](https://cryptobase.substack.com/).*

Follow on [Medium](https://medium.com/@max.petrusenko), [X](https://twitter.com/petrusenko_max), or [LinkedIn](https://www.linkedin.com/in/max-petrusenko-40574b4a) for more.

If this gave you a cleaner way to read the AI race, share it with one person who is still counting benchmarks.
