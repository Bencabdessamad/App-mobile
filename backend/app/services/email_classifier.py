"""Deterministic, explainable e-mail classification (J4). Pure: no database, no network, no clock, no randomness.

Input: the fields already stored for a message (sender, subject, body preview). Output: a category, a confidence, a
fixed-text explanation and the ids of the rules that matched. The explanation and the indicators are built from rule
descriptions and ids only: they never quote the message.

How a decision is taken
-----------------------
* Every rule has a weight in (0, 1). A category's score combines its matched rules as ``1 - prod(1 - weight)``: two
  independent weak signals reinforce each other, one weak signal alone never reaches the threshold.
* A category is *eligible* when its score is at least ``MIN_CONFIDENCE`` (0.60). Nothing eligible -> ``other``.
* ``rejection`` and ``interview_invitation`` both eligible -> ``other`` (conflicting wording is never resolved by a guess).
* Mass-mailing markers win over weak application wording: a ``newsletter`` score >= 0.75 beats any
  rejection / interview / response score below 0.85.
* Otherwise the first eligible category wins, in this order: rejection, interview_invitation, recruiter_response,
  newsletter, job_offer.
* ``job_offer`` is switched off as soon as the message talks about *the reader's own application* (it is then a
  response, not an opportunity). It is also withheld when the sender looks like a mass mailing (``sender.bulk`` /
  ``sender.bulk_name``) and there is neither a newsletter footer nor personal outreach (``offer.outreach``): the result
  is then ``other`` with a note saying so.
* ``rejection`` rules carry a recruitment-context level: "strong" (candidature, recruitment, "you applied", "thank you for
  applying", a position or job application...; the thanks only give context, a refusal still needs its own wording) or "medium" (it also accepts "your application"). A regret without that context ("we regret to
  inform you that your profile photo...") is never a rejection, and ``unfortunately`` alone never is either.
  Conditional wording ("if you are not selected...") never counts as a rejection.
* ``interview_invitation`` needs an interview term AND a scheduling/invitation term. Without strong recruitment context
  only an explicit *interview* invitation/confirmation counts: a bare call / phone-call / "échange téléphonique" proposal
  (``interview.call``) is what sales and support write too, so it counts only with strong context. Podcast, journalist,
  user-research, customer-feedback or product-demo vocabulary removes the interview rules altogether, and advice wording ("tips", "how to prepare") in the subject OR the body does too, unless the
  message holds an explicit invitation. An explicit invitation stays one even when phrased conditionally ("if you are
  available, we would like to schedule an interview").
* Messages sent by the user (``direction == outbound``) are ``other``.

Sender rules read the bare address (``sender`` scope) or the display name (``sender_name`` scope), never the raw header.

Text is lower-cased, stripped of accents and apostrophe variants, and whitespace-collapsed before matching, so every
pattern below is written without accents.
"""
import re
import unicodedata
from dataclasses import dataclass

MIN_CONFIDENCE = 0.60
NEWSLETTER_OVERRIDES_BELOW = 0.85  # applicative categories at or above this score are not overridden by a newsletter
NEWSLETTER_OVERRIDE_FROM = 0.75
MAX_CONFIDENCE = 0.97
MAX_BODY_CHARS = 4000
OTHER_NO_EVIDENCE = 0.5
OTHER_WEAK_EVIDENCE = 0.4
CATEGORIES = ("job_offer", "recruiter_response", "interview_invitation", "rejection", "newsletter", "other")
PRIORITY = ("rejection", "interview_invitation", "recruiter_response", "newsletter", "job_offer")

_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "`": "'", "´": "'"})


def normalize(text: str | None) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text.translate(_APOSTROPHES))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    scope: str  # "subject" | "body" | "text" (subject + body) | "sender" (address) | "sender_name"
    pattern: "re.Pattern[str]"
    weight: float
    description: str
    # Skip a match when this pattern matches the part of the same sentence that precedes it ("if you are not selected").
    not_after: "re.Pattern[str] | None" = None
    # Recruitment context the message must show for this rule to count (rejection rules only): "none" | "medium" | "strong".
    context: str = "none"


def _r(id_: str, category: str, scope: str, pattern: str, weight: float, description: str,
       not_after: str | None = None, context: str = "none") -> Rule:
    return Rule(id_, category, scope, re.compile(pattern), weight, description,
                re.compile(not_after) if not_after else None, context)


_CONDITIONAL = r"\b(if|should|unless|in case|when|whether|si|au cas ou|lorsque|dans le cas ou)\b[^.!?]*$"

RULES: tuple[Rule, ...] = (
    # ------------------------------------------------------------------------------------------ rejection
    _r("rejection.regret", "rejection", "text",
       r"\b(nous (avons le regret|regrettons|sommes au regret) de vous (informer|annoncer|faire savoir)|nous sommes au regret|"
       r"we regret to (inform|tell|let) you|we are sorry to (inform|tell) you|we're sorry to (inform|tell) you)\b",
       0.70, "formal regret wording", _CONDITIONAL, "strong"),
    _r("rejection.not_selected", "rejection", "text",
       r"\b(votre candidature n'a pas (ete )?retenue|n'a pas ete retenue|ne (sera|pourra) pas retenue|"
       r"nous n'avons pas retenu votre|pas retenu(e)? pour (la suite|ce poste)|"
       r"(you|your (application|candidacy|profile)) (have |has |were |was |is |are )?not (been )?(selected|chosen|retained)|"
       r"we (have )?decided not to (move|proceed|go) forward|will not be (moving|proceeding|going) forward|"
       r"decided to (move|proceed|go) forward with other candidates|pursue other candidates|other candidates whose|"
       r"(poursuivre|continuer) avec d'autres (candidats|candidatures|profils)|"
       r"ne (pouvons|pourrons|sommes) (malheureusement )?(pas|en mesure) (de )?donner suite|ne donnerons pas suite|"
       r"nous ne (pouvons|sommes pas en mesure de) (pas )?(retenir|donner une suite favorable))\b",
       0.85, "explicit statement that the application is not retained", _CONDITIONAL, "medium"),
    _r("rejection.unsuccessful", "rejection", "text",
       r"\b((application|candidature|candidacy) (was|has been|is) (unsuccessful|declined|rejected|refused)|"
       r"unsuccessful (in|with) your application|candidature (est |a ete )?(refusee|declinee|rejetee)|"
       r"suite defavorable)\b",
       0.80, "application stated as unsuccessful or declined", _CONDITIONAL, "strong"),
    _r("rejection.position_filled", "rejection", "text",
       r"\b(le poste (a ete |est )?(deja )?pourvu|position (has been|is now|was) (already )?filled)\b",
       0.70, "position stated as already filled", _CONDITIONAL, "strong"),
    _r("rejection.unfortunately", "rejection", "text", r"\b(malheureusement|unfortunately)\b",
       0.30, "weak negative marker (never sufficient alone)", _CONDITIONAL, "strong"),
    # ------------------------------------------------------------------------------------ interview_invitation
    _r("interview.invitation", "interview_invitation", "text",
       r"\b(invitation (a|to) (un |an |the |l'|votre )?(entretien|interview|entrevue)|interview invitation|"
       r"invitation (d'|pour l')(entretien|interview|entrevue)|"
       r"(vous )?invit(e|ons|er) (a|to) (un|an|the|notre|our) (entretien|interview|entrevue)|"
       r"(aimerions|souhaiterions|souhaitons|voudrions) (vous )?(organiser|planifier|fixer) un entretien\b(?! (telephonique|tel\b|visio))|"
       r"we(?: would|'d) like to (invite you to|schedule an?|arrange an?) (an? )?interview|"
       r"pleased to invite you to (an? )?interview|happy to invite you to (an? )?interview|"
       r"nous avons le plaisir de vous (inviter|convier) (a|pour) (un|une|votre) (entretien|interview|entrevue)|"
       r"vous (propose|proposons) (un|une) (entretien|interview|entrevue))\b",
       0.85, "explicit invitation to an interview"),
    _r("interview.meet", "interview_invitation", "text",
       r"\b((aimerions|souhaiterions|souhaitons|voudrions) (vous )?(rencontrer|inviter|echanger avec vous)|"
       r"we(?: would|'d) like to (meet you|speak with you|invite you)|"
       r"nous avons le plaisir de vous (inviter|convier)|vous (propose|proposons) (un|une) (rendez-vous|echange|rencontre))\b",
       0.50, "invitation to meet"),
    # A bare call / phone-call proposal is also what sales, support and surveys write: it only counts with strong
    # recruitment context (see the interview gate in classify()), never on its own.
    _r("interview.call", "interview_invitation", "text",
       r"\b((aimerions|souhaiterions|souhaitons|voudrions) (vous )?(organiser|planifier|fixer) un "
       r"(entretien (telephonique|tel|visio)|echange (telephonique|visio)|appel( telephonique| visio)?|call)|"
       r"vous (propose|proposons) (un|une) (entretien (telephonique|visio)|echange (telephonique|visio)|appel|call)|"
       r"we(?: would|'d) like to (invite you to|schedule|arrange|set up|book|organi[sz]e) (an? )?"
       r"(quick |short |brief |introductory |initial )?(phone |video |teams |zoom )?(call|chat))\b",
       0.85, "invitation to a call (needs recruitment context)"),
    _r("interview.confirmation", "interview_invitation", "text",
       r"\b(confirmation de (votre|l') ?entretien|interview confirmation|your interview (is|has been|was) (scheduled|confirmed)|"
       r"votre entretien (est|a ete|sera) (confirme|planifie|fixe|prevu)|rappel (de|:) (votre )?entretien|interview reminder|"
       r"reminder:? (your )?interview|rescheduled interview|entretien reporte)\b",
       0.80, "interview confirmation or reminder wording"),
    _r("interview.term", "interview_invitation", "text",
       r"\b(entretien (d'embauche|rh|technique|telephonique|de recrutement|avec)|interviews?|entrevue|phone screen|"
       r"screening call|test technique|technical test|coding (test|challenge)|rencontre avec (l'equipe|notre|le manager|le responsable))\b",
       0.50, "interview term"),
    _r("interview.scheduling", "interview_invitation", "text",
       r"\b(planifier|programmer|fixer (un|une|la|le)|convenir d'un|schedule|arrange|rescheduling|"
       r"(vos|vos prochaines) disponibilites|your availabilit(y|ies)|creneaux?|time slots?|"
       r"(choose|pick|select) a (time|slot|date)|choisir un creneau|calendly\.com|cal\.com|doodle\.com)\b",
       0.40, "scheduling wording"),
    # -------------------------------------------------------------------------------------- recruiter_response
    _r("response.received", "recruiter_response", "text",
       r"\b(nous avons bien recu votre (candidature|dossier|cv)|votre candidature (a bien ete|est bien) (recue|enregistree|transmise)|"
       r"we (have )?(successfully )?received your (application|resume|cv)|your application (has been|was) (received|submitted|sent)|"
       r"accuse de reception)\b",
       0.70, "acknowledgment of receipt of the application"),
    _r("response.review", "recruiter_response", "text",
       r"\b(en cours (d'examen|d'etude|de traitement)|etudions (attentivement )?votre (candidature|profil|dossier)|"
       r"being reviewed|under review|we are reviewing|reviewing your (application|profile)|will get back to you|"
       r"reviendrons vers vous|reviendra vers vous|vous recontacter|we will be in touch|"
       r"keep your (cv|resume|profile) on file|conserverons votre (cv|candidature|profil))\b",
       0.60, "status wording about the review of an application"),
    _r("response.request", "recruiter_response", "text",
       r"\b((pourriez-vous|pouvez-vous|merci de) (nous )?(envoyer|transmettre|fournir|completer|preciser|confirmer)|"
       r"could you (please )?(send|provide|share|confirm)|please (send|provide|share|confirm|complete)|complete your application)\b",
       0.30, "request for information"),
    _r("response.followup", "recruiter_response", "text",
       r"\b(suite a votre candidature|following (up on )?your application|concernant votre candidature|"
       r"regarding your application|about your application|re: (your )?application|re: candidature)\b",
       0.55, "reference to the reader's application"),
    _r("application.yours_fr", "recruiter_response", "text",
       r"\b(votre candidature|candidature (pour|au poste|a l'offre)|vous avez postule)\b",
       0.50, "mentions the reader's application (French)"),
    _r("application.yours_en", "recruiter_response", "text",
       r"\b(your application (for|to|at|with|was|has|is)|your candidacy|you applied (for|to))\b",
       0.50, "mentions the reader's application (English)"),
    _r("application.thanks", "recruiter_response", "text",
       r"\b((thank you|thanks) for (applying|your application|your interest in (the|our) (position|role))|"
       r"merci (d'avoir postule|pour votre candidature|de votre candidature))\b",
       0.60, "thanks for applying"),
    _r("sender.ats", "recruiter_response", "sender",
       r"@([a-z0-9-]+\.)*(greenhouse|lever|workable|smartrecruiters|myworkday|myworkdayjobs|teamtailor|ashbyhq|recruitee|"
       r"jobvite|icims|bamboohr|breezy|personio|taleo|successfactors|welcomekit|flatchr|talentsoft|beetween|"
       r"digitalrecruiters)\.[a-z]{2,}>?$",
       0.20, "sent through an applicant-tracking system"),
    # ---------------------------------------------------------------------------------------------- job_offer
    _r("offer.hiring", "job_offer", "text",
       r"\b(nous recrutons|we are hiring|we're hiring|now hiring|is hiring|poste a pourvoir|postes a pourvoir|offre d'emploi|"
       r"offre de poste|offre de mission|job offer|job opportunity|opportunite (professionnelle|de poste|d'emploi|de mission|de carriere)|"
       r"career opportunity)\b",
       0.75, "recruitment announcement"),
    _r("offer.join", "job_offer", "text",
       r"\b(join our team|rejoignez (notre|l') ?equipe|rejoignez-nous|open position|job opening|vacanc(y|ies)|nouvelle mission)\b",
       0.50, "invitation to join a team or fill a position"),
    _r("offer.looking_for", "job_offer", "text",
       r"\b(nous recherchons|recherchons (un|une)|we are (looking|searching) for|we're looking for|je suis a la recherche de|"
       r"je recherche (un|une))\b",
       0.50, "a role is being searched for"),
    _r("offer.role", "job_offer", "text",
       r"\b(developpeu(r|se)|developer|ingenieu?r|engineer|data (scientist|engineer|analyst)|devops|back-?end|full[- ]?stack|"
       r"consultant|chef de projet|product (manager|owner)|tech lead|architecte|architect)\b",
       0.30, "job title"),
    _r("offer.outreach", "job_offer", "text",
       r"\b(je me permets de (vous )?contacter|i came across your (profile|cv|resume)|i found your (profile|cv)|"
       r"j'ai (decouvert|vu|trouve) votre profil|votre profil (a retenu|m'a interesse|nous a interesse)|"
       r"your (profile|background) (caught|stood out|would be a great fit|matches)|are you open to|"
       r"seriez-vous (ouvert|interesse)|etes-vous (ouvert|interesse))\b",
       0.45, "personal outreach about an opportunity"),
    _r("offer.terms", "job_offer", "text",
       r"\b(cdi|cdd|freelance|temps plein|full[- ]time|part[- ]time|teletravail|salaire|salary|tjm|remuneration)\b",
       0.30, "contract or pay terms"),
    _r("sender.jobboard_offer", "job_offer", "sender",
       r"@([a-z0-9-]+\.)*(linkedin|indeed|glassdoor|monster|hellowork|welcometothejungle|apec|jobteaser|free-work|cadremploi|"
       r"regionsjob|jobijoba|stepstone)\.[a-z]{2,}>?$",
       0.15, "sent by a job board"),
    # ------------------------------------------------------------------------------------------- newsletter
    _r("newsletter.unsubscribe", "newsletter", "text",
       r"\b(unsubscribe|se desinscrire|desinscription|se desabonner|desabonnement|manage (your )?(email )?(preferences|subscriptions?)|"
       r"gerer (vos|mes) (preferences|abonnements)|opt[- ]out)\b",
       0.60, "unsubscribe marker of a mass mailing"),
    _r("newsletter.preferences", "newsletter", "text",
       r"\b((modifier|mettre a jour|gerer|changer|ajuster) (vos|mes|ses|les) (preferences|parametres d'abonnement|"
       r"parametres de communication|parametres d'e-?mail)|"
       r"(update|manage|change|edit) (your )?(e-?mail |subscription |communication |notification )?(preferences|settings|subscription)|"
       r"(e-?mail|subscription|communication) (preferences|settings)|parametres d'abonnement|preferences de communication)\b",
       0.60, "subscription-preferences footer of a mass mailing"),
    _r("newsletter.receiving", "newsletter", "text",
       r"\b(vous recevez (cet|ce|cette) (e-?mail|message|courriel|lettre)|vous avez recu (cet|ce) (e-?mail|message) (car|parce que)|"
       r"vous (vous etes|etes) (inscrit|abonne)e?|cet (e-?mail|message) (vous )?a ete envoye (a|car|parce)|"
       r"you are receiving this (e-?mail|message|newsletter)|you're receiving this (e-?mail|message|newsletter)|"
       r"you (are|were|have been) (subscribed|signed up)|you (signed|subscribed) up|this (e-?mail|message) was sent to|"
       r"sent to you because)\b",
       0.50, "explains why the recipient is on a mailing list"),
    _r("newsletter.campaign", "newsletter", "text",
       r"\b(campagne (e-?mail|d'e-?mailing|marketing)|(e-?mail|marketing) campaign|e-?mailing|mass mailing)\b",
       0.40, "campaign wording"),
    _r("newsletter.word", "newsletter", "text", r"\b(newsletter|infolettre|mailing list|liste de diffusion)\b",
       0.50, "newsletter wording (a mere mention is not enough)"),
    _r("newsletter.view_in_browser", "newsletter", "text",
       r"\b(view (this email |it )?in (your )?browser|voir (cet email |ce message )?dans (votre|le) navigateur|"
       r"afficher (ce message |cet email )?dans (votre|le) navigateur|trouble viewing)\b",
       0.50, "view-in-browser marker of a mass mailing"),
    _r("newsletter.digest", "newsletter", "text",
       r"\b(weekly digest|daily digest|resume (hebdomadaire|quotidien)|nouvelles offres|new jobs?( for you| matching| near)|"
       r"job alerts?|alertes? emploi|jobs? (you might like|recommended for you|for you|near you)|offres (pour vous|recommandees|correspondant)|"
       r"recommended jobs|top picks)\b",
       0.60, "digest or job-alert wording"),
    _r("newsletter.marketing", "newsletter", "text",
       r"\b(code promo|promo code|[0-9]+ ?% (off|de reduction)|-[0-9]+ ?%|black friday|soldes|offre speciale|special offer|"
       r"limited time|ne manquez pas|don't miss|webinar|webinaire|register now|inscrivez-vous)\b",
       0.40, "marketing wording"),
    _r("sender.bulk", "newsletter", "sender",
       r"^(newsletters?|news|marketing|mailing|digest|promo|promotions?|campaigns?)([._+-][^@]*)?@",
       0.50, "mass-mailing sender address"),
    _r("sender.bulk_name", "newsletter", "sender_name", r"\b(newsletter|digest|infolettre)\b",
       0.50, "mass-mailing sender name"),
    _r("sender.jobboard_news", "newsletter", "sender",
       r"@([a-z0-9-]+\.)*(linkedin|indeed|glassdoor|monster|hellowork|welcometothejungle|apec|jobteaser|free-work|cadremploi|"
       r"regionsjob|jobijoba|stepstone)\.[a-z]{2,}>?$",
       0.15, "sent by a job board"),
)
RULES_BY_ID = {r.id: r for r in RULES}
assert len(RULES_BY_ID) == len(RULES)

# Wording that makes the message about the reader's own application: a job offer is then out of the question.
_APPLICATION_RULES = frozenset({
    "application.yours_fr", "application.yours_en", "application.thanks", "response.received", "response.followup",
})
# Recruitment context. "strong": the message is about hiring or candidates (single words such as profile, position, role, job
# are NOT enough: "your profile photo", "the position of your account"). "medium": strong, or it names the reader's own
# application / candidacy (enough for an explicit "not retained / not selected" sentence, not for a bare "we regret").
_STRONG_CONTEXT = re.compile(
    r"\b(candidature|candidat(e|s)?|candidates?|candidacy|recrutement|recruitment|recruiting|recruiters?|recruteurs?|hiring|"
    r"job application|application (for|to) (the|a|an|our) [^.!?]{0,40}?\b(position|role|job|post|vacancy|opening|internship)\b|"
    r"thank(s| you) for applying|you applied|applied (for|to)|applying (for|to)|postul(er|e|ez|ee|ation)|poste (de|d')|(ce|le|au|votre) poste|"
    r"offre d'emploi|job (opening|offer|posting)|open position|processus de selection|selection process|"
    r"entretien d'embauche|ressources humaines|human resources)\b"
)
_MEDIUM_CONTEXT = re.compile(r"\b(your|this|votre|cette|notre) (application|candidacy|candidature)\b")
# Interviews that are not recruitment (media, research): never an invitation without strong recruitment context.
_NON_RECRUITMENT = re.compile(
    r"\b(podcast|journalist|journaliste|magazine|reportage|documentary|documentaire|user research|customer research|"
    r"market research|research (study|project|participants?)|etude (utilisateurs?|de marche|client)|"
    r"recherche utilisateurs?|etude de cas|feedback|customer (success|service|support|experience)|service client|"
    r"(your|votre) experience (with|avec|sur)|product demo|demonstration|demo of|demonstration de)\b"
)
# Informational wording around interviews (advice, webinars): it never makes an invitation (subject AND body).
_TIPS = re.compile(
    r"\b(conseils?|astuces?|guide|tips?|how to|comment (reussir|preparer|se preparer)|prepare|questions? (frequentes|courantes)|"
    r"common (interview )?questions|ace (your|the) interview|webinar|webinaire)\b"
)
_INTERVIEW_STRONG = frozenset({"interview.invitation", "interview.confirmation"})


@dataclass(frozen=True)
class Classification:
    category: str
    confidence: float
    explanation: str
    indicators: tuple[str, ...]


@dataclass(frozen=True)
class _Text:
    subject: str
    body: str
    sender: str  # the normalised address only ("jane@corp.example")
    sender_name: str = ""

    @property
    def both(self) -> str:
        return f"{self.subject} {self.body}".strip()


def _first_match(rule: Rule, text: _Text) -> str | None:
    """The scope of the first acceptable match of ``rule`` (subject before body), or None."""
    if rule.scope == "sender":
        return "sender" if rule.pattern.search(text.sender) else None
    if rule.scope == "sender_name":
        return "sender_name" if rule.pattern.search(text.sender_name) else None
    scopes = {"subject": (("subject", text.subject),), "body": (("body", text.body),),
              "text": (("subject", text.subject), ("body", text.body))}[rule.scope]
    for name, haystack in scopes:
        for m in rule.pattern.finditer(haystack):
            if rule.not_after is not None and rule.not_after.search(haystack[max(0, m.start() - 60):m.start()]):
                continue
            return name
    return None


def _combine(weights: list[float]) -> float:
    remaining = 1.0
    for w in weights:
        remaining *= 1.0 - w
    return round(1.0 - remaining, 2)


def _address(sender: str | None) -> str:
    """The bare, normalised address, whether stored as ``a@b.c`` or ``Name <a@b.c>``."""
    raw = sender or ""
    m = re.search(r"<([^<>]*)>", raw)
    return normalize(m.group(1) if m else raw)


def classify(*, sender: str | None, subject: str | None, body: str | None, sender_name: str | None = None,
             direction: str = "inbound") -> Classification:
    if direction == "outbound":
        return Classification("other", OTHER_NO_EVIDENCE, "Message sent by the account owner: not classified.", ())
    text = _Text(normalize(subject), normalize((body or "")[:MAX_BODY_CHARS]), _address(sender), normalize(sender_name))
    matched: dict[str, list[tuple[Rule, str]]] = {c: [] for c in PRIORITY}
    for rule in RULES:
        where = _first_match(rule, text)
        if where is not None:
            matched[rule.category].append((rule, where))
    ids = {r.id for hits in matched.values() for r, _ in hits}

    # ---- gates: evidence that must (not) be present for a category to count at all
    if ids & _APPLICATION_RULES:
        matched["job_offer"] = []  # about the reader's own application: a response, never an opportunity
    strong = bool(_STRONG_CONTEXT.search(text.both))
    medium = strong or bool(_MEDIUM_CONTEXT.search(text.both))
    # a refusal needs recruitment context, at the level its rule asks for
    matched["rejection"] = [h for h in matched["rejection"]
                            if h[0].context == "none" or (strong if h[0].context == "strong" else medium)]
    if matched["rejection"] and {r.id for r, _ in matched["rejection"]} == {"rejection.unfortunately"}:
        matched["rejection"] = []  # a weak negative marker alone proves nothing
    # interviews: without strong recruitment context only the explicit wordings count, and media / research interviews
    # never do; advice about interviews (subject or body) never does unless the wording is explicit
    interview = matched["interview_invitation"]
    if not strong:
        interview = [h for h in interview if h[0].id in _INTERVIEW_STRONG]
        if _NON_RECRUITMENT.search(text.both):
            interview = []
    interview_ids = {r.id for r, _ in interview}
    if _TIPS.search(text.both) and not interview_ids & _INTERVIEW_STRONG:
        interview, interview_ids = [], set()
    has_term = bool(interview_ids & {"interview.term", "interview.meet", "interview.invitation", "interview.confirmation",
                                      "interview.call"})
    has_schedule = bool(interview_ids & {"interview.scheduling", "interview.invitation", "interview.confirmation",
                                          "interview.call"})
    matched["interview_invitation"] = interview if (has_term and has_schedule) else []

    scores = {c: _combine([r.weight for r, _ in hits]) for c, hits in matched.items()}
    eligible = {c for c, s in scores.items() if s >= MIN_CONFIDENCE}
    # A mass-mailing sender address is a signal on its own, but not enough to call the message a newsletter. Combined with
    # recruitment wording it makes a job offer unproven: only personal outreach wording keeps it.
    bulk_sender = bool(ids & {"sender.bulk", "sender.bulk_name"})
    withheld_offer = bulk_sender and "newsletter" not in eligible and "offer.outreach" not in ids
    if withheld_offer:
        eligible.discard("job_offer")

    if {"rejection", "interview_invitation"} <= eligible:
        return _other(matched, scores, "conflicting rejection and interview wording; left unclassified")
    chosen: str | None = None
    if "newsletter" in eligible and scores["newsletter"] >= NEWSLETTER_OVERRIDE_FROM and all(
        scores[c] < NEWSLETTER_OVERRIDES_BELOW for c in ("rejection", "interview_invitation", "recruiter_response")
    ):
        chosen = "newsletter"
    else:
        chosen = next((c for c in PRIORITY if c in eligible), None)
    if chosen is None:
        note = ("the sender looks like a mass mailing and there is no personal outreach: not treated as a job offer"
                if withheld_offer and scores["job_offer"] >= MIN_CONFIDENCE else None)
        return _other(matched, scores, note)
    hits = matched[chosen]
    indicators = tuple(f"{r.id}@{where}" for r, where in hits)
    confidence = min(scores[chosen], MAX_CONFIDENCE)
    reasons = "; ".join(f"{r.description} ({where})" for r, where in hits)
    return Classification(chosen, confidence, f"Classified as {chosen} (confidence {confidence:.2f}): {reasons}.", indicators)


def _other(matched: dict[str, list[tuple[Rule, str]]], scores: dict[str, float], note: str | None) -> Classification:
    indicators = tuple(f"{r.id}@{where}" for hits in matched.values() for r, where in hits)
    if note is not None:
        return Classification("other", OTHER_WEAK_EVIDENCE,
                              f"Classified as other (confidence {OTHER_WEAK_EVIDENCE:.2f}): {note}.", indicators)
    if indicators:
        best = max(scores, key=lambda c: (scores[c], -PRIORITY.index(c)))
        return Classification(
            "other", OTHER_WEAK_EVIDENCE,
            f"Classified as other (confidence {OTHER_WEAK_EVIDENCE:.2f}): evidence too weak for any category "
            f"(best: {best} {scores[best]:.2f}, threshold {MIN_CONFIDENCE:.2f}).", indicators)
    return Classification("other", OTHER_NO_EVIDENCE,
                          f"Classified as other (confidence {OTHER_NO_EVIDENCE:.2f}): no category indicator found.", ())
