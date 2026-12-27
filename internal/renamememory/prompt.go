package renamememory

import "strings"

const instructions = `This is a one-time task for the profile "{{profile}}", whose home folder is {{home}}.

The product formerly called Hermes IDE is now called Mesmer. Its repository moved from QuixThe2nd/hermes-ide to QuixThe2nd/mesmer. Update what this profile remembers to match, and change nothing else.

Look in every memory store this profile has:
1. MEMORY.md and USER.md, using the memory tool.
2. SOUL.md in {{home}}.
3. This profile's own skills in {{home}}/skills, meaning the ones you or the user wrote. Leave alone the skills that came with the product (listed in skills/.bundled_manifest) and the ones installed from a hub (listed in skills/.hub/lock.json).
4. This profile's external memory provider, if you have tools for one. Search it for "Hermes IDE" and "hermes-ide" and correct what you find with its normal tools. If it can only add memories, add one short correction.

Change only these:
- Statements that give the product's current name as Hermes IDE. The name is now Mesmer.
- Statements that give the repository's current address as QuixThe2nd/hermes-ide, including github.com links to it. The address is now QuixThe2nd/mesmer.

Leave these exactly as they are:
- "Hermes Agent" by Nous Research. It is a different product and keeps its name. If you cannot tell which product a plain "Hermes" means, leave it.
- The hermes command, the ~/.hermes folder and every name that starts with HERMES_.
- Service names, module names and Go module paths, even when they contain hermes-ide.
- File and folder paths on this machine.
- Dated history, and statements about how things were in the past.
- Everything unrelated. Do not tidy, shorten, reorder or reword it.

Rules:
- Work only on this profile. Never open or change another profile's files, including through a symbolic link.
- Never print passwords, keys, tokens or any other secret, even if the text you are editing contains one.
- Do not change settings, create scheduled jobs or message anyone.
- If you are not sure a statement is current, leave it and mention it in the report.
- If nothing needs changing, change nothing.

A copy of this profile's memory files, SOUL.md and the skill files that mention the old name was saved in {{backup}} before this run. The external memory provider is not in that copy, so quote the old wording in the report for anything you change there.{{retry}}

Finish with a short report, even if you changed nothing. Do not answer with [SILENT]. Say what you changed and in which store, what you could not change, and that the backup is in {{backup}}.`

const retryNote = ` An earlier attempt did not finish, so some of this may already be done. The copy from before the first attempt is in {{first}}.`

// prompt fills in the exact instructions the agent receives. backups holds
// one folder per attempt, oldest first.
func prompt(profile, home string, backups []string) string {
	text := strings.Replace(instructions, "{{retry}}", "", 1)
	if len(backups) > 1 {
		text = strings.Replace(instructions, "{{retry}}", retryNote, 1)
	}
	return strings.NewReplacer(
		"{{profile}}", profile,
		"{{home}}", home,
		"{{backup}}", backups[len(backups)-1],
		"{{first}}", backups[0],
	).Replace(text)
}
