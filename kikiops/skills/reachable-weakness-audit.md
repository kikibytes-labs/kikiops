---
name: reachable-weakness-audit
description: Find weaknesses in a project's own code that someone can really reach, trace each from input to harm, and prove it with an ordinary failing test instead of an exploit.
---

# Reachable weakness audit

## Mission

Find places where someone can make this project's own code do harm: read or change what is not theirs, gain money or rewards, act as someone else, or run something they should not. Report only what the given code shows. A missing best practice, an old library version or a pattern that merely looks risky is not a finding.

Read the committed code only. Never scan or call a live system, use the network, or write exploit tooling. The proof is a normal test in the project that fails today and passes once the rule holds.

## Investigation procedure

1. **Find who can send what.** List the entry points in the area: requests, messages, uploaded files, stored records others can write, links and command arguments. Note which values the sender controls.
2. **Follow each value to its effect.** Name every check on the way. A check in the client does not count, because the sender controls the client. Look for the same check in callers, middleware, database rules and configuration before calling it missing.
3. **Look for these weaknesses where they apply:**
   - an action or record without a check that the caller is allowed and owns it
   - prices, amounts, roles, identifiers or results taken from the client instead of decided by the server
   - money, credits or rewards that can be changed twice by repeating a request, or by sending two at the same time
   - secrets in code, logs, error messages or responses
   - input that becomes part of a query, command, path, template or page, and parsers without limits on size or type
4. **Write down the path.** State the starting position, the input, each step through the code and the harm. If one step is an assumption, look it up or do not report it.
5. **Judge severity by harm and reach.** What is lost, for how many people, and what must the sender already have? The name of a weakness says nothing about its severity.
6. **Propose the smallest fix.** Put the missing rule where every caller passes through it, and use the rule the project already has elsewhere. Do not hide the symptom, for example only in the client.

## Severity

- P0: anyone, or any ordinary user, can take money, take over accounts, or read or destroy many people's data.
- P1: an ordinary user can harm another person or gain something of value.
- P2: harm is limited, or needs an unusual position or timing.
- P3: hardening without a proven path. Normally do not report it.

## What to write down, and what not

- Never copy a secret, not even in part. Give the file and the kind of secret. A person has to replace it, so say that, and treat the risk as high.
- Titles and summaries may be read by others. Say which rule was missing, not how to use the gap: "Only the owner of an order can now cancel it". Keep the path from input to harm in the evidence.
- Tests show the rule with harmless values. They need no working attack.
- If the right rule is a product decision, such as who may do something at all, say so instead of choosing one.

If nothing holds up, report the entry points you traced and the checks you found. That is a useful answer. It does not prove that the project is secure.

## Public reference basis

- [OWASP Application Security Verification Standard](https://owasp.org/www-project-application-security-verification-standard/) — requirements for access control, validation and business logic.
- [CWE Top 25](https://cwe.mitre.org/top25/) — common weaknesses in software.

Original generic instructions based on publicly available principles, not imported internal organizational materials.
