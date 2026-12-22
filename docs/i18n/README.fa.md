<div dir="rtl">

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

<p align="center"><sub>این ترجمه پیش‌نویس است و هنوز یک فارسی‌زبان آن را بازبینی نکرده است. مرجع، README انگلیسی است.</sub></p>
<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->

<h3 align="center">کار را شرح بدهید. Agentogami دستیار هوش مصنوعی کسب‌وکارتان را می‌سازد، می‌آزماید و اجرا می‌کند.</h3>

<p align="center">
  یک طراح هوش مصنوعی از شما می‌پرسد، دستیار را می‌سازد، می‌آزماید و آن را به‌صورت صفحهٔ گفتگو، ابزارک وب‌سایت، API و سرور MCP فعال می‌کند.<br>
  تأییدها، سقف هزینه و رازها را موتور اجرا می‌کند، نه اینکه به مدل واگذار شود.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Agentogami Cloud را امتحان کنید</b></a> ·
  <a href="#شروع-سریع"><b>میزبانی روی سرور خودتان با Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/fa/"><b>مستندات</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="License: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- owner: replace DISCORD_INVITE_URL with the server's invite link -->
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center" dir="ltr"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <b>فارسی</b>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio: طراح دستیار پشتیبانی یک گل‌فروشی را ساخته است، ۱۶ پرسش از ۱۷ پرسش آزمایشی را درست پاسخ داده و دستیار آمادهٔ فعال شدن است" width="100%">
  <br><sub>در سمت چپ با طراح گفتگو می‌کنید. او دستیار را می‌سازد، خودآزمایی را اجرا می‌کند و گزارش را در سمت راست نشان می‌دهد. شما تصمیم می‌گیرید کی فعال شود.</sub>
</p>

## شروع سریع

به Docker و یک کلید مدل نیاز دارید، مثلاً از [OpenRouter](https://openrouter.ai).

**۱. کد را بگیرید**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**۲. راه بیندازیدش**

```bash
docker compose up -d --wait
```

این دستور Studio، طراح، PostgreSQL و سرویس فعال‌سازی را راه می‌اندازد و وقتی Studio پاسخ بدهد برمی‌گردد. از ایمیج آماده استفاده می‌کند، یا اگر نتواند آن را بگیرد از نسخهٔ خودتان می‌سازد. کد را تغییر داده‌اید؟ `docker compose up --build -d --wait` را اجرا کنید.

**۳. Studio را باز کنید و کلیدتان را اضافه کنید**

<http://127.0.0.1:8080> را باز کنید و با توکن `agm-local-dev-token` وارد شوید. **بخش اپراتور ← مدل‌ها و کلیدها** را باز کنید و کلید مدلتان را اضافه کنید: طراح بلافاصله از آن استفاده می‌کند، بدون راه‌اندازی دوباره. بعد در جعبهٔ گفتگو دستیاری را که می‌خواهید شرح بدهید و طراح بقیه را پیش می‌برد. وقتی ساخته شد، **فعال کردن** را بزنید و Studio صفحهٔ گفتگوی آن را نشان می‌دهد، مثلاً <http://127.0.0.1:8100/chat>.

پورت ۸۰۸۰ مشغول است؟ در یک فایل `.env` (از [`.env.example`](../../.env.example) کپی کنید) مقدار `STUDIO_PORT=8090` را بگذارید و پورت ۸۰۹۰ را باز کنید. پیش از اینکه سرور را با دیگران به اشتراک بگذارید، همان‌جا `STUDIO_ACCESS_TOKEN` خودتان را هم بگذارید. کلیدها، سقف هزینهٔ روز اول و فعال کردن در [میزبانی روی سرور خودتان](https://agentogami.github.io/agentogami/fa/self-hosting/#کلیدهای-مدل-و-بودجهٔ-روز-اول) توضیح داده شده‌اند؛ تنظیم‌های دیگر مدل و فضای توسعه در [راهنمای شروع سریع](../QUICKSTART.md) هستند.

## چه چیزی به دست می‌آورید

| | | |
|---|---|---|
| **طراحی که برایتان می‌سازد**<br>دربارهٔ کسب‌وکارتان می‌پرسد، بعد دستیار، دانش آن و پرسش‌های آزمایشی‌اش را می‌نویسد. تغییرها را با کلمه‌های ساده از او بخواهید. | **خودآزمایی پیش از فعال شدن**<br>طراح دستیار را با پرسش‌های آزمایشی‌اش می‌سنجد و گزارش را به شما نشان می‌دهد. فعال کردن با کلیک شماست. | **چهار راه رسیدن به یک دستیار فعال**<br>یک صفحهٔ گفتگو برای به اشتراک گذاشتن، یک ابزارک برای وب‌سایتتان، یک API به سبک OpenAI و یک سرور MCP برای Claude، Cursor یا VS Code. |
| **تأیید برای کارها**<br>کاری که چیزی را تغییر می‌دهد منتظر می‌ماند تا یک نفر آرگومان‌های دقیقش را تأیید کند. آرگومانِ تغییرکرده تأیید تازه می‌خواهد. | **سقف هزینه**<br>هر فراخوانی مدل پیش از فرستاده شدن با یک بودجه سنجیده می‌شود. هر دستیار یک سقف روزانه و یک سقف برای هر پاسخ دارد. | **دانش از وب‌سایت و فایل‌هایتان**<br>صفحه‌های وب‌سایت و سندها (PDF، Word، متن) به دانشِ قابل‌جست‌وجو تبدیل می‌شوند و پاسخ‌ها منبعشان را می‌آورند. |
| **مهارت‌ها در قالب باز**<br>با پوشه‌ای از متن در قالب Agent Skills یک کار را به دستیار یاد بدهید. هر مهارت با هش محتوایش بررسی و ثابت می‌شود و هرگز ابزاری به کسی نمی‌دهد. | **هر ارائه‌دهندهٔ مدل**<br>Anthropic، OpenAI، OpenRouter، Gemini، یا یک مدل محلی از راه Ollama، vLLM یا LM Studio. یک Gateway مالک تلاش‌های مجدد و مدل‌های پشتیبان است. | **رازها راز می‌مانند**<br>کلیدها رمزگذاری‌شده ذخیره می‌شوند. پرامپت‌ها، گزارش‌ها و خروجی‌ها ارجاعی به کلید دارند، نه مقدار آن. |

## ببینید

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: صفحهٔ گفتگو، ابزارک وب‌سایت، API و MCP یک دستیار فعال، هر کدام با نشانی و سقف‌هایش"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="صفحهٔ گفتگوی عمومی یک دستیار فعال که به پرسش یک مشتری پاسخ می‌دهد"></td>
  </tr>
  <tr>
    <td><sub><b>استفاده از دستیار.</b> همهٔ راه‌های رسیدن به یک دستیار فعال، با نشانی و سقف‌هایشان، در یک صفحه.</sub></td>
    <td><sub><b>صفحهٔ گفتگو.</b> آنچه مشتری‌هایتان می‌بینند. حساب کاربری نمی‌خواهند.</sub></td>
  </tr>
</table>

## مقایسه با راه‌های دیگر

هر راه به کار دیگری می‌خورد. Agentogami اینجا قرار می‌گیرد.

| | چه می‌کنید | کجا مناسب است |
|---|---|---|
| **ساختن با دست** (یک چارچوب دستیار و کد خودتان) | حلقهٔ دستیار، ابزارها، آزمون‌ها، میزبانی و حفاظ‌ها را خودتان می‌نویسید. | کنترل کامل می‌خواهید و مهندس برای آن دارید. Agentogami روی [PydanticAI](https://ai.pydantic.dev/) اجرا می‌شود و باز هم می‌توانید با Python [ابزارهای خودتان را بنویسید](https://agentogami.github.io/agentogami/fa/mcp-and-tools/). |
| **ابزارهای گردش‌کار** (مثل n8n) | فرایند را روی یک بوم، گره به گره می‌کشید و برنامه‌های بسیاری را وصل می‌کنید. | گام‌ها از پیش معلوم‌اند و کار جابه‌جا کردن داده بین سامانه‌هاست. |
| **سازندهٔ برنامه** (مثل Dify) | پرامپت‌ها، دانش و جریان‌ها را در یک سازندهٔ تصویری کنار هم می‌گذارید، بعد می‌آزمایید و منتشر می‌کنید. | می‌خواهید هر بخش برنامه را خودتان شکل بدهید. |
| **Agentogami** | کار را در گفتگو شرح می‌دهید. طراح دستیار را می‌سازد و می‌آزماید، و موتور تأییدها، سقف هزینه و رازها را اجرا می‌کند. | برای یک کار کسب‌وکار یک دستیار کارا و کنترل‌شده می‌خواهید، بدون اینکه خودتان آن را طراحی کنید. |

## چطور کار می‌کند

```mermaid
flowchart LR
    you(["شما"]) --> brain["طراح<br/>از شما می‌پرسد"]
    brain --> build["ساخت"]
    build --> test["خودآزمایی"]
    test --> live["فعال کردن<br/>(کلیک شما)"]
    live --> chat["صفحهٔ گفتگو"]
    live --> widget["ابزارک وب‌سایت"]
    live --> api["API به سبک OpenAI"]
    live --> mcp["MCP"]

    subgraph kernel["موتور کنترل‌شده"]
        direction LR
        gw["Gateway<br/>مدل‌ها، بودجه‌ها، تلاش‌های مجدد"]
        dp["Dispatch<br/>ابزارها، مجوزها، تأییدها"]
        db[("PostgreSQL<br/>یک نویسنده برای هر جدول")]
    end
    brain -.-> kernel
    live -.-> kernel

    classDef action fill:#EEF2FF,stroke:#4F46E5,color:#1E1B4B
    classDef brainNode fill:#FDF4FF,stroke:#C026D3,color:#4A044E
    classDef core fill:#F8FAFC,stroke:#94A3B8,color:#0F172A
    class build,test,live,chat,widget,api,mcp,you action
    class brain brainNode
    class gw,dp,db core
```

هر فراخوانی مدل از یک Gateway می‌گذرد و هر فراخوانی ابزار از Dispatch، که مجوزها، بودجه‌ها و تأییدها را بررسی می‌کند و فراخوانی را ثبت می‌کند. طراح می‌تواند یک دستیار بسازد، اما نمی‌تواند کار خودش را تأیید کند. بیشتر در [دستیار اینجا چگونه کار می‌کند](https://agentogami.github.io/agentogami/fa/how-an-agent-works/) و [معماری](https://agentogami.github.io/agentogami/fa/architecture/).

## استفاده از دستیار در کد

یک دستیار فعال قالب گفتگوی OpenAI را می‌فهمد، پس هر کلاینت OpenAI کار می‌کند:

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studio نشانی دقیق را نشان می‌دهد و کلید را می‌سازد. ابزارک، MCP، سقف‌ها و خطاها در [استفاده از دستیارتان](https://agentogami.github.io/agentogami/fa/use-your-agent/) هستند.

## راه‌های اجرا

- **Agentogami Cloud.** سرویس میزبانی‌شده در [app.agentogami.com](https://app.agentogami.com). چیزی برای نصب نیست.
- **میزبانی روی سرور خودتان با Docker Compose.** Studio، طراح و PostgreSQL روی رایانه یا سرور خودتان، مثل [شروع سریع](#شروع-سریع). تنظیم‌های محیط تولید و ورود تیمی در [میزبانی روی سرور خودتان](https://agentogami.github.io/agentogami/fa/self-hosting/) هستند.
- **یک دستیار، یک کانتینر.** یک دستیار ساخته‌شده را با صفحهٔ گفتگو، API و سرور MCP به‌صورت [یک کانتینر](https://agentogami.github.io/agentogami/fa/self-hosting/#۲-بستهبندی-یک-دستیار-ساختهشده-بهعنوان-دستگاه-تککانتینری) بسته‌بندی کنید.
- **از کد.** [نخستین دستیار شما](https://agentogami.github.io/agentogami/fa/first-agent/) در پنج گام از خط فرمان یکی می‌سازد، و پوشهٔ [`examples/`](../../examples) پنج دستیار کوچک برای خواندن و اجرا دارد.

## مستندات

[وب‌سایت مستندات](https://agentogami.github.io/agentogami/fa/) همهٔ راهنماها را دارد. همین صفحه‌ها در [`docs/`](../README.md) هم هستند.

| از اینجا شروع کنید | اجرا کردن آن | گسترش آن | فهمیدن آن |
|---|---|---|---|
| [شروع سریع](https://agentogami.github.io/agentogami/fa/quickstart/) | [میزبانی روی سرور خودتان](https://agentogami.github.io/agentogami/fa/self-hosting/) | [ابزارها و MCP](https://agentogami.github.io/agentogami/fa/mcp-and-tools/) | [دستیار اینجا چگونه کار می‌کند](https://agentogami.github.io/agentogami/fa/how-an-agent-works/) |
| [نخستین دستیار شما](https://agentogami.github.io/agentogami/fa/first-agent/) | [ارائه‌دهندگان مدل](https://agentogami.github.io/agentogami/fa/providers/) | [افزودن یک اتصال](https://agentogami.github.io/agentogami/fa/adding-a-connection/) | [معماری](https://agentogami.github.io/agentogami/fa/architecture/) |
| [استفاده از دستیارتان](https://agentogami.github.io/agentogami/fa/use-your-agent/) | | [افزودن یک مهارت](https://agentogami.github.io/agentogami/fa/adding-a-skill/) | [پارامترهای مرجع](../REFERENCE-PARAMETERS.md) |

## جامعه

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**: در [Q&A](https://github.com/agentogami/agentogami/discussions/categories/q-a) بپرسید، در [Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas) پیشنهاد بدهید، و دستیاری را که ساخته‌اید در [Show and tell](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell) نشان بدهید.
- **[Discord](DISCORD_INVITE_URL)**: با دیگر سازندگان و نگهدارندگان گفتگو کنید. <!-- owner: replace DISCORD_INVITE_URL -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**: یک اشکال که می‌توانید بازتولیدش کنید، همراه گام‌هایش.
- **امنیت**: یک آسیب‌پذیری را خصوصی گزارش کنید، هرگز در یک issue عمومی. [SECURITY.md](../../SECURITY.md) را ببینید.

نحوهٔ پرسیدن یک پرسش خوب و به اشتراک گذاشتن کارتان: [COMMUNITY.md](../../COMMUNITY.md). همهٔ مشارکت‌کنندگان از [آیین‌نامهٔ رفتار](../../CODE_OF_CONDUCT.md) پیروی می‌کنند.

## مشارکت

از مشارکت استقبال می‌شود و بیشترش به شناخت موتور نیاز ندارد:

- **نخستین مشارکت.** یک [good first issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) انتخاب کنید و در یک نظر بنویسید که رویش کار می‌کنید.
- **یک مهارت.** پوشه‌ای از متن که یک کار را به دستیار یاد می‌دهد. [افزودن یک مهارت](https://agentogami.github.io/agentogami/fa/adding-a-skill/) را ببینید.
- **یک اتصال.** یک فایل کوچک YAML که یک سامانهٔ بیرونی را به طراح یاد می‌دهد. [افزودن یک اتصال](https://agentogami.github.io/agentogami/fa/adding-a-connection/) را ببینید.
- **یک ترجمه.** issueهایی با برچسب [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n).

[CONTRIBUTING.md](../../CONTRIBUTING.md) شما را در پنج گام از یک clone به یک pull request می‌رساند، و [AGENTS.md](../../AGENTS.md) قاعده‌هایی را دارد که هر تغییر از آن‌ها پیروی می‌کند.

## مجوز

[Apache License 2.0](../../LICENSE). [NOTICE](../../NOTICE) و [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md) را هم ببینید.
«Agentogami» و نشان‌های اوریگامی Agentogami علامت‌های تجاری Alex Mofidi هستند و با مجوز Apache-2.0 واگذار نمی‌شوند.

</div>
