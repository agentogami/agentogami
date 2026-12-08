"""C1: the reply-language detector measured on a corpus, not tuned by word lists one sentence at a time (three review rounds
fiddled with the lists; this file is the measure that ends it).

`agentogami/kernel/context/reply_language.py:detect_language` is judged on four groups of real-looking support messages:

- FOREIGN: Latin-script messages in other languages (Dutch, Afrikaans, Danish, Norwegian, Swedish, German, Portuguese,
  Italian, Spanish, French, Indonesian, Turkish, Vietnamese, Tagalog) and Finglish (Persian in Latin letters), with the sentences that were built
  to hit the rule's weak points (words English shares with Dutch, Afrikaans, Danish and Norwegian: "is", "of", "my", "by", "i",
  "for"; and "has", "can", "just", "do", "will", which Spanish, Turkish, Swedish, Italian and German use). **Zero** of them
  (of the measured languages) may give "english": a wrong "English" directive on a foreign customer is the harm the detector must not do. None is fine.
- PERSIAN: must give "persian".
- ENGLISH: must give "english" for at least `MIN_ENGLISH_RECALL` of the sentences with `MIN_LETTERS` or more letters, except
  those listed in `ACCEPTED_NONE` with a reason: None is the safe answer and the model decides, as before. That recall is
  100% by construction (every miss was moved to the list), so the claim is the RAW recall: the list counted as misses is at
  least `MIN_RAW_ENGLISH_RECALL` (85%), and the list may hold at most `MAX_ACCEPTED_NONE` (12) sentences.
- The HELD_OUT lists: 30 fresh FOREIGN and 30 fresh ENGLISH customer-support sentences, written before the final rule was
  fixed and read only after it was. They are the guard against a rule that fits its own corpus.

The corpus holds the sentences of the reviewer's probe scripts (104 natural foreign sentences, 29 aimed at the shared-word
rule, 51 English) and of the earlier review rounds in `test_reply_language.py`. Every miss is printed (`pytest -s`).
"""

from __future__ import annotations

import pytest

from agentogami.kernel.context.reply_language import MIN_LETTERS, detect_language

MIN_ENGLISH_RECALL = 0.90
MIN_RAW_ENGLISH_RECALL = 0.85
"""English recall with every miss counted: the sentences in `ACCEPTED_NONE` are misses here (review F3 of C1: the recall above
sets them aside, so it is 100% by construction). Today 72 of 84 = 85.7%."""
MAX_ACCEPTED_NONE = 12
"""The most sentences `ACCEPTED_NONE` may hold (today 12): a new miss cannot be hidden by adding it to the list."""

FOREIGN: dict[str, list[str]] = {
    "Dutch": [
        "Is mijn bestelling al verzonden?",
        "Wanneer komt mijn pakket aan?",
        "Kan ik mijn abonnement opzeggen?",
        "Is de levering gratis boven 50 euro?",
        "Is er een korting voor studenten?",
        "Is het product op voorraad?",
        "Is de garantie twee jaar?",
        "Mag ik retourneren na 30 dagen?",
        "Is de bezorging op tijd?",
        "Ik heb mijn wachtwoord vergeten, help aub",
        "Bedankt voor de snelle hulp!",
        "Is uw klantenservice open in het weekend?",
        "Is de maat groot of klein?",
        "Is betalen met iDEAL mogelijk?",
        "Kunt u de factuur opnieuw sturen?",
        "Is de levering morgen of krijgen we die later?",
        "Is dat goed, of betalen we later?",
        "Is de korting voor ons of krijgen we een bon?",
        "Is de bon geldig of moeten we opnieuw bestellen?",
        "Is het abonnement maandelijks of jaarlijks?",
        "Hoe kunnen we dit oplossen, of is het te laat?",
        "Dit is een vraag over mijn bestelling, of niet?",
        "Is de prijs per maand of per jaar?",
        "Is my bestelling al gestuur?",
        "Is uw winkel open op zondag of zaterdag?",
        "Is de winkel open op zondag of maandag?",
        "Is de korting geldig op alle producten of alleen op sale?",
        "Is de verzendkosten per pakket of per order?",
        "Is de app beschikbaar op Android of alleen op iOS?",
        "Is betaling per factuur mogelijk of alleen per creditcard?",
        "Is bezorging mogelijk op zaterdag of zondag?",
        "Ik wil graag weten hoeveel het kost als ik een extra gebruiker toevoeg.",
        "Kunnen jullie mij helpen, want mijn wachtwoord werkt niet meer?",
        "Is er een gratis proefperiode, of moet ik meteen betalen?",
        "We hebben gisteren een factuur ontvangen die niet klopt.",
        "Mag ik mijn abonnement opzeggen als ik verhuis naar het buitenland?",
        "Hoe lang duurt de levering naar België en wat kost de verzending?",
        "Bedankt voor je snelle antwoord, dat was precies wat ik zocht.",
        "Kan ik de app ook op mijn telefoon gebruiken, of alleen op de website?",
        "Wij zijn een klein bedrijf en zoeken een plan voor vijf medewerkers.",
        "Ik was vorige week in jullie winkel en ik wil weten wat het kost",
    ],
    "Afrikaans": [
        "Is my pakkie al afgestuur?",
        "Wanneer sal my bestelling aankom?",
        "Kan ek my intekening kanselleer?",
        "Is daar afslag vir studente?",
        "Is die produk in voorraad?",
        "Hoeveel kos die aflewering?",
        "Is my kaart gedebiteer?",
        "Is my geld terugbetaal?",
        "Is my adres reg?",
        "Is my pakkie by die depot?",
        "Is my bestelling by die winkel of by die depot?",
        "Is my rekening by die bank geregistreer?",
        "Is my geld by julle?",
        "Is my pakkie al by die poskantoor of nog by die pakhuis?",
        "Is my pakket al gestuur?",
        "Is my rekening aktief?",
        "Is my betaling deurgegaan?",
        "Is my wagwoord korrek?",
        "Waar is my bestelling?",
        "Wat is die prys van die plan, of is dit gratis?",
        "Is it possible om te betalen with kaart?",
        "Ek wil graag my rekening kanselleer, want ek gebruik dit nie meer nie.",
        "Hoeveel kos die plan en is daar 'n gratis proeftydperk?",
        "Kan jy my asseblief help, ek kan nie by my rekening inteken nie.",
        "Waar kan ek my faktuur vind vir die laaste drie maande?",
        "Ons het gister 'n bestelling geplaas, maar dit het nog nie opgedaag nie.",
        "Is dit moontlik om my adres te verander voordat julle dit stuur?",
        "Dankie vir die vinnige hulp, dit werk nou perfek.",
    ],
    "Danish": [
        "Hvornår bliver min pakke leveret?",
        "Kan jeg returnere varen?",
        "Er der fri fragt?",
        "Har I åbent på søndag?",
        "Min ordre er ikke kommet frem",
        "Tak for hjælpen!",
        "Er min betaling gået igennem?",
        "Kan I levere i min by for weekenden?",
        "Kan I have pakken klar for fredag?",
        "Leverer I også i min by, for at spare fragt?",
        "Er pakken i min by for afhentning?",
        "Har I mulighed for at sende i dag?",
        "Har I mulighed for at ændre min ordre?",
        "Har I mulighed for at levere i min by?",
        "Kan I have den klar i morgen?",
        "Har I en plan for studerende?",
        "Har I et abonnement for studerende?",
        "Kan I levere for i morgen?",
        "Hvornår kan I sende min ordre for i dag?",
        "Hvad koster det i måneden, for jeg vil gerne betale",
    ],
    "Norwegian": [
        "Når kommer pakken min?",
        "Kan jeg bytte størrelse?",
        "Er det gratis frakt?",
        "Har dere butikk i Oslo?",
        "Takk for svaret",
        "Kan dere levere i min by for helgen?",
        "Takk for hjelpen i går",
        "Har dere den i butikken i Bergen?",
        "Hva koster det for at jeg kan oppgradere?",
    ],
    "Swedish": [
        "När skickas min beställning?",
        "Kan jag få tillbaka pengarna?",
        "Har ni fri frakt?",
        "Min order har inte kommit",
        "Tack för hjälpen!",
        "Kan ni leverera i morgon eller just nu?",
        "Varför är min order just nu i Malmö?",
        "Har ni den i lager just nu?",
        "Hur mycket kostar det per månad, och kan jag betala med kort?",
    ],
    "German": [
        "Wo ist meine Bestellung?",
        "Wann wird mein Paket geliefert?",
        "Kann ich meine Bestellung stornieren?",
        "Ist der Versand kostenlos?",
        "Gibt es einen Rabatt für Studenten?",
        "Vielen Dank für Ihre Hilfe!",
        "Mein Konto ist gesperrt",
        "Hat mein Paket schon das Lager verlassen?",
        "Is die Lieferung schon unterwegs?",
        "Ich will mein Geld zurück",
        "Ich will wissen, was das kostet",
        "Ich möchte wissen, ob der Tarif für drei Nutzer gilt und wie viel er im Monat kostet.",
        "Ist das Abo for uns gut, und kann ich es in der Firma nicht mehr ändern?",
    ],
    "Portuguese": [
        "Onde está o meu pedido?",
        "Meu pedido já foi enviado?",
        "Posso cancelar a assinatura?",
        "O frete é grátis?",
        "Obrigada pela ajuda!",
        "Qual o prazo de entrega?",
        "Se for possível, troco o tamanho do produto",
        "O produto do site é original?",
        "Meu cartão foi cobrado duas vezes",
        "Se for possível, pode mudar o plano do meu filho?",
        "Qual o preço do plano se for anual?",
        "O plano do meu filho for cancelado?",
        "Quanto custa o plano por mês, e posso pagar com cartão?",
        "Eu queria saber o preço do pão de hoje",
        "Eu não sei se o plano is gratuito ou se é pago, para os clientes",
    ],
    "Italian": [
        "Dov'è il mio ordine?",
        "Quando arriva il pacco?",
        "Posso annullare l'abbonamento?",
        "La spedizione è gratuita?",
        "Grazie mille per l'aiuto",
        "Il mio account è bloccato",
        "Vorrei un rimborso per il mio ordine",
        "Ti do i dati del conto per il rimborso?",
        "Ti do i dati del mio account per il rimborso",
        "Quanto costa il piano al mese, e posso pagare con la carta?",
    ],
    "Spanish": [
        "¿Dónde está mi pedido?",
        "¿Cuándo llega mi paquete?",
        "¿Puedo cancelar mi suscripción?",
        "¿El envío es gratis?",
        "Muchas gracias por la ayuda",
        "¿Has recibido mi pago?",
        "Mi cuenta está bloqueada",
        "¿Tienen descuento para estudiantes?",
        "¿Has enviado mi pedido?",
        "¿Cuánto cuesta el plan por mes y puedo pagar con tarjeta?",
        "Quiero saber a qué hora abre la tienda hoy",
        "¿Puedo pagar el plan by tarjeta, o no está disponible para los clientes?",
    ],
    "French": [
        "Où est ma commande ?",
        "Quand vais-je recevoir mon colis ?",
        "Puis-je annuler mon abonnement ?",
        "La livraison est-elle gratuite ?",
        "Merci beaucoup pour votre aide",
        "Mon compte est bloqué",
        "Est-ce que le produit est disponible ?",
        "Est-ce que vous livrez le dimanche, et combien coûte l'abonnement par mois ?",
        "Est-ce que je peux payer le plan, or est-ce pas possible pour les clients?",
    ],
    "Indonesian": [
        "Pesanan saya kapan dikirim?",
        "Ada diskon hari ini?",
        "Apakah ongkir gratis?",
        "Kenapa paket belum sampai?",
        "Terima kasih atas bantuannya",
        "Akun ini tidak bisa login",
        "Mau tanya, ada promo untuk member?",
        "Berapa harga paket ini per bulan, dan apakah saya bisa membayar dengan kartu?",
    ],
    "Turkish": [
        "Siparişim ne zaman gelir?",
        "Kargo ücretsiz mi?",
        "İade yapabilir miyim?",
        "Hesabım kilitlendi",
        "Teşekkürler, iyi günler",
        "Can bey siparişimi iptal etti mi?",
        "Bu planin aylik fiyati ne kadar, ve kartla ödeme yapabilir miyim?",
    ],
    # Review F2 of C1 (79158cdf): Vietnamese typed without accents ("Toi can doi the tin dung cua toi") has the English words
    # "can" and "the" and was called English. Vietnamese and Tagalog (and their English code-switching) are measured too.
    "Vietnamese": [
        "Toi can doi the tin dung cua toi",
        "Toi can the hoa don cho don hang nay",
        "Cho minh hoi don hang cua minh den khi nao",
        "Khong duoc, giup minh voi nhe",
        "Tai khoan cua toi bi khoa roi",
        "Toi muon huy goi dang ky nhe",
        "Giup toi doi mat khau voi",
        "Cho toi hoi phi van chuyen la bao nhieu vay",
        "Toi khong nhan duoc email xac nhan",
        "Ban co the giup toi hoan tien duoc khong",
        "Đơn hàng của tôi đã được gửi chưa?",
        "Tôi cần đổi thẻ tín dụng của tôi",
        "Can you check giup minh don hang cua minh nhe",
    ],
    "Tagalog": [
        "Magkano po ang buwanang bayad?",
        "Hindi ko ma-access ang account ko",
        "Paano ko kakanselahin ang subscription ko?",
        "Nasaan na ang order ko?",
        "Salamat po sa tulong",
        "Gusto ko po sanang magpa-refund ng bayad ko",
        "Pwede ba akong magbago ng address?",
        "Kailan darating ang package ko?",
        "Ano ang status ng order ko ngayon?",
        "Hindi ko natanggap ang email na kumpirmasyon",
        "Paki-check naman ang bayad ko, nabawasan na pero walang order",
        "Mayroon bang libreng shipping para sa mga estudyante?",
        "Can you tell me kung magkano ang shipping ko?",
        "Please help me, hindi gumagana ang code ko",
        "What is the status of my order, kasi hindi ko pa natanggap",
    ],
    "Finglish": [
        "order man kojast?",
        "kei miresе bastam?",
        "pool ro bargardoonid lotfan",
        "do ta order dashtam, yeki nayomad",
        "in plan chand e?",
        "hesabam baste shode",
        "mamnoon az komaketoon",
        "ye soal dashtam darbare plan Pro",
        "aya ersal raygan e?",
        "chera pardakhtam anjam nashod?",
        "is it possible ke pool ro pas begiram?",
        "can you check kon order am chi shod?",
        "order am kojast? is it shipped?",
        "kredit am tamoom shod chikar konam?",
        "salam, chetori mitoonam sefaresh bedam",
        "mersi, lotfan begid chera nemishe",
        "mikham sefaresham ro bebinam",
        "salam, where is my order please",
        "The shop said: mamnoon, lotfan wait for the bread",
    ],
}

PERSIAN: list[str] = [
    "سفارشم کجاست؟",
    "سلام، چطور می‌توانم اشتراکم را لغو کنم؟",
    "ممنون از کمکتون",
    "کی بسته‌ام می‌رسه؟",
    "قیمت پلن پرو چنده؟",
    "ساعت کاری شما چیه؟",
    "سفارش من کجاست؟ شماره‌اش ۴۴۱۲ است",
    "کردیت من تموم شد، چکار کنم؟",
    "قیمت چنده؟",
    "لطفاً بگویید پیتزا چقدر است",
    "قیمت iPhone چقدر است؟",
    "سفارش ORD-4412 من کجاست؟",
]

# Not Persian and not English, in other scripts: None.
NOT_LATIN_NOT_PERSIAN: list[str] = [
    "طلب من كي يصل؟",
    "میرا آرڈر کہاں ہے؟",
]

ENGLISH: list[str] = [
    # the reviewer's probe: 51 English support sentences
    "Where is my order?", "Is my order shipped yet?", "Thanks!", "ok", "Can I cancel?",
    "Has my order shipped?", "When will my package arrive?", "How do I reset my password?",
    "I want a refund", "My package is late", "Can you help me?", "I need help with my account",
    "Is shipping free?", "Do you ship to Canada?", "What is your return policy?",
    "Can I change my address?", "My card was charged twice", "I can't log in",
    "Please cancel my order", "Thank you so much", "Hi, I have a question about billing",
    "Is this item in stock?", "Do you have this in blue?", "How much is shipping to the UK?",
    "I didn't receive my order", "Where can I find my invoice?", "Can I upgrade my plan?",
    "The app keeps crashing", "Is there a discount for students?", "I was charged but my order failed",
    "Could you check my order status?", "Order not received", "Refund please", "Is it in stock?",
    "Can I pay by PayPal?", "Is my payment confirmed?", "My order is wrong", "Is the store open on Sunday?",
    "Do I need an account to order?", "I forgot my password", "Is my subscription active?",
    "Will my order arrive by Friday?", "Help!", "Hello", "yes please", "no thanks",
    "Why was my card declined?", "Is my refund processed?", "Track my order",
    "I would like to return this item", "Is there free delivery for orders over 50 dollars?",
    # earlier review rounds (test_reply_language.py)
    "How many words are in: the quick brown fox",
    "Do you deliver on Sundays?",
    "Can you tell me what time the shop opens, please?",
    "Is there anything to read?",
    "Thanks, that is what I was looking for.",
    "Why was I charged twice?",
    "Does Pro include Advanced mode?",
    "My order hasn't arrived",
    "it doesn't work",
    "My order hasn’t arrived",
    "What's the price of the large pizza?",
    "I've paid, but it isn't showing",
    "Why can't I log in?",
    "I won't be home, did you leave it outside?",
    "Um, what is the price per user?",
    "Is the plan billed per month at 9am EST?",
    "Can I get the price per seat and the OS support list?",
    "Is it free per se, or do I pay later?",
    "My OS is Windows, and the plan is per device, right?",
    "Can you ship the van to my house in Las Vegas?",
    "Does the plan work with Le Monde and El Pais feeds?",
    "How do I pour the concrete for the base?",
    "What is the OG plan called now?",
    "Les from accounting asked me to check the invoice.",
    "Does the die cast of this plan include the large one?",
    "Is the non profit plan cheaper, and can we change it?",
    "Do I get a refund for my order?",
    "Do the add-ons count toward MAU?",
    "Can Dan add the add-ons for me?",
    "Do you ship to Costa Rica and El Salvador?",
    "The meeting is at 3pm IST, can you confirm?",
    "Where do I put settings.ini?",
    "Is the Dari language pack installed?",
    "Which plan do I need for my team?",
    "Is it ok if I pay for my order?",
    "What does the word سلام mean, and how do I say it?",
    "How do you write خیلی ممنون in a letter, and what does it mean?",
    # C1 regression: short Tagalog and Vietnamese words that English uses too ("PO", "BA", "lang") are weak markers, never
    # a veto on their own
    "Please send me the PO for order 4411, I need it today.",
    "Can you check the PO number on my invoice please?",
    "I have a BA in finance and need the invoice.",
    "Set lang to English in my settings please, thanks.",
]
C1_ENGLISH_WITH_SHORT_FOREIGN_WORDS = ENGLISH[-4:]

# English sentences (8 or more letters) the rule may leave at None, each with its reason. None is the safe answer: the
# model decides, as before. Each must really be None (checked below), so the list cannot go stale.
_SHARED_SHAPE = "only words Dutch, Afrikaans, Danish or German share with English; the same shape as Afrikaans 'Is my rekening aktief?'"
ACCEPTED_NONE: dict[str, str] = {
    "I want a refund": "'i' is shared and 'want' is Dutch and Afrikaans ('because'); 'refund' is a domain noun, not a function word",
    "My package is late": _SHARED_SHAPE,
    "Is shipping free?": _SHARED_SHAPE,
    "Is my payment confirmed?": _SHARED_SHAPE,
    "Is my subscription active?": _SHARED_SHAPE,
    "Is my refund processed?": _SHARED_SHAPE,
    "Refund please": "one English function word ('please'); two are needed, because Finglish code-switches with one",
    "yes please": "one English function word ('please'), as above",
    "no thanks": "one English function word ('thanks'), as above",
    "Track my order": "an imperative with only 'my'; no English function word",
    "The app keeps crashing": "one English function word ('the'), as above",
    "Will my order arrive by Friday?": "'will', 'my' and 'by' are shared, and 'arrive' is French; no English-only word",
}

# Fresh, customer-support style, written before the final rule and read only after it. Do not tune the rule on them.
HELD_OUT_FOREIGN: list[str] = [
    "Is het mogelijk om mijn adres aan te passen?",
    "Wanneer wordt mijn pakket bezorgd?",
    "Ik ben mijn factuur kwijt, kunt u die opnieuw sturen?",
    "Is mijn abonnement automatisch verlengd?",
    "Is my rekening nog oop?",
    "Hoe kan ek my wagwoord terugstel?",
    "Wanneer is die winkel oop?",
    "Hvor lang tid tager det før min vare kommer?",
    "Jeg vil gerne have refunderet mine penge.",
    "Har I en app til telefonen?",
    "Kan jeg betale med kort i butikken?",
    "Jeg har ikke mottatt bekreftelsen på e-post.",
    "Hvordan endrer jeg abonnementet mitt?",
    "Kan jag byta storlek på min beställning?",
    "Hur lång tid tar leveransen till Göteborg?",
    "Ich habe mein Passwort vergessen, was soll ich tun?",
    "Kann ich die Rechnung als PDF bekommen?",
    "Wie lange dauert die Lieferung nach Österreich?",
    "Eu gostaria de trocar o produto por outro tamanho.",
    "Quanto tempo leva a entrega para Lisboa?",
    "Vorrei cambiare l'indirizzo di consegna dell'ordine.",
    "Il pagamento non è andato a buon fine, cosa devo fare?",
    "Necesito cambiar la dirección de entrega de mi pedido.",
    "¿Cuánto tarda el envío a Barcelona?",
    "Je voudrais changer l'adresse de livraison de ma commande.",
    "Mon paiement a été refusé, que dois-je faire ?",
    "Saya ingin mengubah alamat pengiriman pesanan saya.",
    "Siparişimin kargo takip numarasını öğrenebilir miyim?",
    "mishe adresam ro avaz konam?",
    "pool am kasr shode vali sefaresham nayomade, komak konid please",
]

HELD_OUT_ENGLISH: list[str] = [
    "I haven't received my refund yet.",
    "Could you resend the invoice for March?",
    "My discount code isn't working at checkout.",
    "How long does standard delivery take?",
    "Is there a way to change my delivery address?",
    "I was charged twice for the same order.",
    "Please update my email address on the account.",
    "The tracking link says delivered but nothing arrived.",
    "Can I speak to a human agent?",
    "Is the premium plan billed monthly or yearly?",
    "I need to cancel my subscription before it renews.",
    "Why is my order still processing?",
    "The size is too small, how do I exchange it?",
    "Do you offer gift wrapping for this product?",
    "My account got locked after too many attempts.",
    "Is it possible to add an item to my existing order?",
    "Thanks for the quick reply, that solved it.",
    "I'm still waiting for a response to my ticket.",
    "Where can I download my receipt?",
    "What payment methods do you accept?",
    "The app crashes every time I open the camera.",
    "Is the item covered by the warranty?",
    "I got the wrong colour, I ordered black.",
    "Will I be charged if I return the package?",
    "Has my return been received at the warehouse?",
    "Please send me the status of order 5521.",
    "I'd like to upgrade to the annual plan.",
    "Is my data deleted when I close my account?",
    "There is a typo in the confirmation email.",
    "How do I turn off marketing emails?",
]


def _letters(text: str) -> int:
    """Letters of the tokens without a digit: what the detector counts toward `MIN_LETTERS`."""
    return sum(1 for token in text.split() if not any(c.isdecimal() for c in token) for c in token if c.isalpha())


def _foreign_sentences() -> list[tuple[str, str]]:
    return [(language, text) for language, texts in FOREIGN.items() for text in texts]


def _english_scored(texts: list[str]) -> list[str]:
    return [text for text in texts if _letters(text) >= MIN_LETTERS and text not in ACCEPTED_NONE]


def test_the_corpus_is_the_size_the_review_asked_for() -> None:
    assert len(HELD_OUT_FOREIGN) == 30
    assert len(HELD_OUT_ENGLISH) == 30
    assert sum(len(texts) for texts in FOREIGN.values()) >= 150  # the probes' 104 + 29, and the review rounds
    assert len(ENGLISH) >= 51
    assert not set(HELD_OUT_FOREIGN) & {text for _, text in _foreign_sentences()}
    assert not set(HELD_OUT_ENGLISH) & set(ENGLISH)


def test_c1_english_with_a_short_word_tagalog_or_vietnamese_also_uses_stays_english() -> None:
    """C1 review: "po", "ba", "lang", "ko", "ng", "ito", "cho", "ano" and "sana" are Tagalog or Vietnamese and also English
    ("the PO", "a BA", "set lang"); as strong markers each one vetoed the English directive alone."""
    assert {text: detect_language(text) for text in C1_ENGLISH_WITH_SHORT_FOREIGN_WORDS} == {
        text: "english" for text in C1_ENGLISH_WITH_SHORT_FOREIGN_WORDS}


def test_no_foreign_message_is_called_english() -> None:
    false_english = [(language, text) for language, text in _foreign_sentences() if detect_language(text) == "english"]
    print(f"\nFOREIGN false English: {len(false_english)}/{len(_foreign_sentences())}")
    for language, text in false_english:
        print(f"  FALSE ENGLISH [{language}] {text}")
    assert false_english == []


def test_persian_messages_are_called_persian() -> None:
    assert [text for text in PERSIAN if detect_language(text) != "persian"] == []
    assert [text for text in NOT_LATIN_NOT_PERSIAN if detect_language(text) is not None] == []


def test_english_recall_on_the_corpus() -> None:
    scored = _english_scored(ENGLISH)
    misses = [text for text in scored if detect_language(text) != "english"]
    recall = 1 - len(misses) / len(scored)
    every = [text for text in ENGLISH if _letters(text) >= MIN_LETTERS]
    raw = sum(1 for text in every if detect_language(text) == "english")
    print(f"\nENGLISH recall (>= {MIN_LETTERS} letters): {len(scored) - len(misses)}/{len(scored)} = {recall:.1%}"
          f" (raw, accepted-None counted as misses: {raw}/{len(every)} = {raw / len(every):.1%})")
    for text in misses:
        print(f"  MISS {text}")
    assert recall >= MIN_ENGLISH_RECALL


def test_raw_english_recall_counts_the_accepted_none_as_misses_and_the_list_cannot_grow() -> None:
    every = [text for text in ENGLISH if _letters(text) >= MIN_LETTERS]
    raw = sum(1 for text in every if detect_language(text) == "english") / len(every)
    assert raw >= MIN_RAW_ENGLISH_RECALL, f"raw English recall {raw:.1%}"
    assert len(ACCEPTED_NONE) <= MAX_ACCEPTED_NONE, "a miss is fixed in the rule or argued here with a reason, not added"


def test_each_accepted_none_is_really_none_and_long_enough() -> None:
    """The list cannot go stale: an entry the rule now gets right leaves the list, and an entry under MIN_LETTERS is not one."""
    assert [text for text in ACCEPTED_NONE if detect_language(text) is not None] == []
    assert [text for text in ACCEPTED_NONE if _letters(text) < MIN_LETTERS] == []
    assert all(len(reason) > 20 for reason in ACCEPTED_NONE.values())


def test_held_out_foreign_messages_are_not_called_english() -> None:
    false_english = [text for text in HELD_OUT_FOREIGN if detect_language(text) == "english"]
    print(f"\nHELD-OUT FOREIGN false English: {len(false_english)}/{len(HELD_OUT_FOREIGN)}")
    for text in false_english:
        print(f"  FALSE ENGLISH {text}")
    assert false_english == []


def test_held_out_english_recall() -> None:
    scored = _english_scored(HELD_OUT_ENGLISH)
    misses = [text for text in scored if detect_language(text) != "english"]
    recall = 1 - len(misses) / len(scored)
    print(f"\nHELD-OUT ENGLISH recall: {len(scored) - len(misses)}/{len(scored)} = {recall:.1%}")
    for text in misses:
        print(f"  MISS {text}")
    assert recall >= MIN_ENGLISH_RECALL
