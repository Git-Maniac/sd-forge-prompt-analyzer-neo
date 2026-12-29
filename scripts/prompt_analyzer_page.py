# The "Prompt Analyzer" tab in the main menu (in front of "Settings").
#
# It has its own boxes for the prompt and the negative prompt. The buttons "From txt2img" and "From img2img"
# copy the text of these pages into them. The text you see in the boxes of the tab is the text that is measured.
#
#   - "Check tags"    looks up every tag on Danbooru and e621 and shows the number of posts
#   - "Save tags"    saves both tag tables as CSV files
#
# The work is done by the files in the folder prompt_analyzer_lib:
#   prompt_draw.py   opens the {a|b|c} choices and finds the tags
#   tag_lookup.py    asks Danbooru and e621
#   e621_export.py   downloads the tag list of e621
#   save_tags.py    writes the tables as CSV files
# This file only builds the tab and connects the buttons. It does not change the generation.

import html
from concurrent.futures import ThreadPoolExecutor, as_completed

import gradio as gr
from prompt_analyzer_lib import e621_export, prompt_draw, save_tags, tag_lookup

from modules import script_callbacks, shared

TAG_HEADERS = tag_lookup.ROW_HEADERS
# the column "Wiki" holds links, so it is Markdown
TAG_DATATYPES = ["str", "number", "number", "str", "str", "str", "str", "str", "str", "str", "str", "markdown", "str"]

# The two ways to sort the tag tables (both from the most posts to the fewest).
# The first one is the default. The names are the same as the column names.
SORT_CHOICES = ["Danbooru posts", "e621 posts"]


# ---------------------------------------------------------------------------
# Button "Check tags"
# ---------------------------------------------------------------------------

# Gives the setting "Tag cache expires after (days)". A broken or empty value gives the default.
def read_cache_days():
    value = getattr(shared.opts, "prompt_analyzer_cache_days", tag_lookup.CACHE_DAYS_DEFAULT)
    try:
        return float(value)
    except (TypeError, ValueError):
        return tag_lookup.CACHE_DAYS_DEFAULT


# True if the setting "Look up posts with the previous tag" is on
def read_pair_column():
    return bool(getattr(shared.opts, "prompt_analyzer_pair_column", tag_lookup.PAIR_COLUMN_DEFAULT))


# Takes the two addresses from the settings (so a changed address is used at the next "Check tags")
def apply_site_urls():
    for site in tag_lookup.DEFAULT_SITE_URLS:
        url = getattr(shared.opts, f"prompt_analyzer_{site}_url", "")
        tag_lookup.set_site_url(site, url)


# Takes the limits from the settings (so a changed limit is used at the next "Check tags")
def apply_limits():
    for name in tag_lookup.DEFAULT_LIMITS:
        tag_lookup.set_limit(name, getattr(shared.opts, f"prompt_analyzer_{name}", tag_lookup.DEFAULT_LIMITS[name]))


# Takes the setting "Ask e621 for implications and reverse aliases" (used at the next "Check tags")
def apply_e621_extras():
    tag_lookup.set_e621_extras(getattr(shared.opts, "prompt_analyzer_e621_extras", tag_lookup.E621_EXTRAS_DEFAULT))


# Puts the rows in order, from the most posts to the fewest.
# "sort_by" is one of SORT_CHOICES. The other site and then the name decide when the posts are equal.
# Pony only tags always come last: they have 0 posts on purpose, so they must not be mixed with unknown tags
# (0 posts and a real problem), which come right after the tags with posts.
def sort_rows(rows, sort_by):
    clean_rows = []
    for row in rows:
        # an empty table gives an empty row (or a row without cells): skip it
        if len(row) == 0 or not row[0]:
            continue
        clean_rows.append(row)

    # False (0) sorts before True (1), so the Pony only tags go to the end
    if sort_by == "e621 posts":
        return sorted(clean_rows, key=lambda row: (tag_lookup.is_pony_tag(row[0]), -row[2], -row[1], row[0]))

    return sorted(clean_rows, key=lambda row: (tag_lookup.is_pony_tag(row[0]), -row[1], -row[2], row[0]))


# The orange progress bar as a small piece of HTML (Gradio 4.40 cannot show its own bar on one component only).
# The colors are written here, only once.
BAR_COLOR = "#f97316"
BAR_BACKGROUND = "rgba(128, 128, 128, 0.25)"
WARNING_COLOR = "#f97316"

def make_progress_bar(done, total, text):
    percent = round(100 * done / total)
    return (
        f'<div style="background:{BAR_BACKGROUND}; border-radius:6px; overflow:hidden;">'
        f'<div style="background:{BAR_COLOR}; width:{percent}%; padding:4px 8px; white-space:nowrap; color:white; min-width:fit-content;">'
        f"{html.escape(text)}</div></div>"
    )


# The warning for missing brackets as HTML (empty if all brackets are fine)
def make_bracket_warning(prompt, negative):
    texts = [prompt_draw.check_braces(prompt, "Prompt"), prompt_draw.check_braces(negative, "Negative prompt")]
    texts = [text for text in texts if text != ""]
    if not texts:
        return ""

    message = "Warning, brackets do not match (" + "; ".join(texts) + "). The {a|b|c} choices there are not opened, so some tags can be wrong."
    return f'<div style="color:{WARNING_COLOR}; margin-bottom:6px;">{html.escape(message)}</div>'


# The states of the buttons "Check tags", "Stop" and "Save tags". The rules are written here only:
#   - "Check tags" can be clicked if no check runs (a second click would start a second check)
#   - "Stop" can be clicked if a check runs
#   - "Save tags" can be clicked if no check runs and a table has at least one row
#     (during a check the tables are only half filled)
def make_button_states(running, has_rows):
    check_button = gr.update(interactive=not running)
    stop_button = gr.update(interactive=running)
    save_button = gr.update(interactive=has_rows and not running)
    return check_button, stop_button, save_button


# "Stop" was clicked: no check is running any more. The tables tell if there is something to save.
def stop_clicked(prompt_rows, negative_rows):
    rows = save_tags.remove_empty_rows(prompt_rows) + save_tags.remove_empty_rows(negative_rows)
    return make_button_states(running=False, has_rows=len(rows) > 0)


# The six outputs of the check: the message (with the warning), the two tables and the states of the three buttons
# ("running" says if the check goes on, see make_button_states).
# "rows" holds the rows of both tables ({"prompt": {tag: row}, "negative": {tag: row}}).
def make_outputs(warning, text, rows, sort_by, running):
    prompt_table = make_table(list(rows["prompt"].values()), sort_by)
    negative_table = make_table(list(rows["negative"].values()), sort_by)
    has_rows = len(rows["prompt"]) > 0 or len(rows["negative"]) > 0
    check_button, stop_button, save_button = make_button_states(running, has_rows)
    return warning + text, prompt_table, negative_table, check_button, stop_button, save_button


# The text for the end message if the tag list of e621 could not be downloaded
def make_export_problem(error):
    fallback = "the old list was used" if e621_export.is_available() else "e621 was asked online"
    return f" The e621 tag list could not be downloaded ({error}), {fallback}."


# This is a generator: every "yield" updates the page, so the bar and the tables fill up while the tags are looked up.
#
# Only THIS function (one thread) writes to the cache. The worker threads only read it and give back their answers,
# so the cache can not get mixed up. Before the check, the tag list of e621 is downloaded if it is missing or too old.
# The check has two steps:
#   1. every tag is looked up (several at the same time); a row appears as soon as its tag is done
#   2. the pairs "tag + the tag before it" are looked up (this needs the answers of both tags, so it comes second)
def check_tags_clicked(prompt, negative, sort_by):
    prompt_tags, prompt_partners = prompt_draw.collect_tags_with_partners(prompt)
    negative_tags, negative_partners = prompt_draw.collect_tags_with_partners(negative)
    lists = {"prompt": (prompt_tags, prompt_partners), "negative": (negative_tags, negative_partners)}
    rows = {"prompt": {}, "negative": {}}

    warning = make_bracket_warning(prompt, negative)

    if len(prompt_tags) + len(negative_tags) == 0:
        message = "No tags found in the prompt and in the negative prompt."
        yield make_outputs(warning, message, rows, sort_by, running=False)
        return

    # every tag once (a tag can be in both lists); the Pony tags are not looked up, their rows are made at once
    lookup_tags = []
    done = 0
    for tag in prompt_tags + negative_tags:
        if tag in lookup_tags:
            continue
        if tag_lookup.is_pony_tag(tag):
            done += 1
            continue
        lookup_tags.append(tag)

    for list_name, (tags, _partners) in lists.items():
        for tag in tags:
            if tag_lookup.is_pony_tag(tag):
                rows[list_name][tag] = tag_lookup.make_pony_row(tag)

    total = done + len(lookup_tags)

    # switch "Check tags" off and "Stop" on at once
    bar = make_progress_bar(done, total, f"Checking {len(lookup_tags)} tags ...")
    yield make_outputs(warning, bar, rows, sort_by, running=True)

    cache = tag_lookup.load_cache()
    max_age_days = read_cache_days()
    apply_site_urls()
    apply_limits()
    apply_e621_extras()
    results_by_tag = {}

    # the tag list of e621 (only if there are tags to look up). If it fails, the check goes on without a new list.
    export_problem = ""
    if lookup_tags and tag_lookup.export_needs_download(max_age_days):
        try:
            for step, steps, text in e621_export.update(tag_lookup.USER_AGENT):
                yield make_outputs(warning, make_progress_bar(step, steps, text), rows, sort_by, running=True)
        except Exception as error:
            print(f"[Prompt Analyzer] could not download the e621 tag list: {error}")
            export_problem = make_export_problem(error)

    pool = ThreadPoolExecutor(max_workers=tag_lookup.MAX_PARALLEL_TAGS)
    try:
        # step 1: the tags
        futures = {pool.submit(tag_lookup.look_up_tag, cache, tag, max_age_days): tag for tag in lookup_tags}

        for future in as_completed(futures):
            tag = futures[future]
            results = future.result()
            results_by_tag[tag] = results
            tag_lookup.store_results(cache, tag, results)

            # the row of this tag in the table(s) where it is (without the pair, that comes in step 2)
            for list_name, (tags, _partners) in lists.items():
                if tag in tags:
                    rows[list_name][tag] = tag_lookup.make_row(tag, results["danbooru"], results["e621"])

            done += 1
            bar = make_progress_bar(done, total, f"Checked {done} of {total} tags: {tag}")
            yield make_outputs(warning, bar, rows, sort_by, running=True)

            # save every 10 tags, so a stop or a crash does not lose the answers
            if done % 10 == 0:
                tag_lookup.save_cache(cache)

        # step 2: the pairs. The same pair in both lists is asked once.
        pairs = {}
        if read_pair_column():
            for list_name, (tags, partners) in lists.items():
                for tag in tags:
                    partner = partners.get(tag, "")
                    if partner:
                        pairs.setdefault((tag, partner), []).append(list_name)

        pair_futures = {}
        for tag, partner in pairs:
            pair_futures[pool.submit(tag_lookup.look_up_pair, cache, tag, partner, results_by_tag, max_age_days)] = (tag, partner)

        pairs_done = 0
        for future in as_completed(pair_futures):
            tag, partner = pair_futures[future]
            combinations, new_entries = future.result()
            cache.update(new_entries)

            # the row again, now with the pair (a Pony tag is not in results_by_tag and keeps its row)
            if tag in results_by_tag:
                results = results_by_tag[tag]
                for list_name in pairs[(tag, partner)]:
                    rows[list_name][tag] = tag_lookup.make_row(tag, results["danbooru"], results["e621"], partner, combinations)

            pairs_done += 1
            bar = make_progress_bar(pairs_done, len(pairs), f"Checked {pairs_done} of {len(pairs)} pairs: {partner} + {tag}")
            yield make_outputs(warning, bar, rows, sort_by, running=True)
    finally:
        # also after "Stop": the waiting tags are not started, the running ones end by themselves (they write nothing)
        pool.shutdown(wait=False, cancel_futures=True)
        tag_lookup.save_cache(cache)

    message = f"Done: {len(prompt_tags)} tags in the prompt, {len(negative_tags)} in the negative prompt "
    message += "(all choices, each tag once)."
    # the error text can have characters like "<", so it is escaped
    message += html.escape(export_problem)
    yield make_outputs(warning, message, rows, sort_by, running=False)


# The row colors (a soft background, so the text stays readable in the light and in the dark theme).
# The colors are written here, only once.
COLOR_GREEN = "background-color: rgba(34, 197, 94, 0.35)"     # posts on both sites
COLOR_YELLOW = "background-color: rgba(234, 179, 8, 0.35)"    # no posts on one site
COLOR_RED = "background-color: rgba(239, 68, 68, 0.35)"       # no posts on both sites


# Gives the style of one row (the same style for every cell of the row), or no style at all.
# "row" is a table row: [tag, Danbooru posts, e621 posts, note]
def pick_row_style(row):
    tag, danbooru_posts, e621_posts = row[0], row[1], row[2]
    note = row[-1]

    # a Pony only tag is not on the sites on purpose, so it gets no color
    # a failed look up says nothing about the tag either
    if tag_lookup.is_pony_tag(tag) or "error (no answer)" in note:
        return ""

    if danbooru_posts > 0 and e621_posts > 0:
        return COLOR_GREEN
    if danbooru_posts == 0 and e621_posts == 0:
        return COLOR_RED
    return COLOR_YELLOW


# Sorts the rows and gives them as a colored table (a pandas "Styler", which Gradio can show)
def make_table(rows, sort_by):
    import pandas as pd

    rows = sort_rows(rows, sort_by)
    frame = pd.DataFrame(rows, columns=TAG_HEADERS)

    def color_row(row):
        style = pick_row_style(list(row))
        return [style] * len(row)

    return frame.style.apply(color_row, axis=1)


# The "Sort by" choice was changed: sort both tables again (no new look up)
def sort_tables_clicked(sort_by, prompt_rows, negative_rows):
    return make_table(prompt_rows, sort_by), make_table(negative_rows, sort_by)


# ---------------------------------------------------------------------------
# Button "Save tags"
# ---------------------------------------------------------------------------

# Saves the two tables as they are shown now. The checkpoint selected in the WebUI is part of the file names.
def save_tags_clicked(prompt_rows, negative_rows):
    checkpoint = getattr(shared.opts, "sd_model_checkpoint", "")
    # the folder from the settings (read at every click, so a change works at once)
    setting_text = getattr(shared.opts, "prompt_analyzer_save_folder", "")
    folder = save_tags.get_save_folder(setting_text)

    message = save_tags.save_tags(prompt_rows, negative_rows, checkpoint, folder)
    return f"<div>{html.escape(message)}</div>"


# ---------------------------------------------------------------------------
# The prompt boxes of the page
# ---------------------------------------------------------------------------

# The elem_ids of the boxes we need from the txt2img and img2img pages
WATCHED_IDS = ["txt2img_prompt", "txt2img_neg_prompt", "img2img_prompt", "img2img_neg_prompt"]

# elem_id -> box. Filled by on_after_component below.
prompt_boxes = {}


# Forge calls this for every box it creates: the ones we need are kept.
# (The txt2img and img2img pages are made before the tabs of extensions, so the boxes are there in time.)
def on_after_component(component, **kwargs):
    elem_id = kwargs.get("elem_id")
    if elem_id in WATCHED_IDS:
        prompt_boxes[elem_id] = component


script_callbacks.on_after_component(on_after_component)


# Button "From txt2img" / "From img2img": gives the two texts unchanged to the boxes of this tab
def copy_prompts(prompt, negative):
    return prompt, negative


# ---------------------------------------------------------------------------
# The tab
# ---------------------------------------------------------------------------

# Forge calls this once, after the txt2img and img2img pages are made (so their prompt boxes are known).
# It builds the tab. Forge puts the tabs of extensions in front of the tab "Settings".
def on_ui_tabs():
    with gr.Blocks(analytics_enabled=False) as analyzer_tab:
        # The tab has its own boxes, because the boxes of txt2img and img2img are not visible here.
        prompt_box = gr.Textbox(label="Prompt", lines=4, elem_id="prompt_analyzer_prompt")
        negative_box = gr.Textbox(label="Negative prompt", lines=2, elem_id="prompt_analyzer_neg_prompt")
        # the two prompts are not part of the defaults (Settings > Defaults), so the WebUI never writes them into ui-config.json
        prompt_box.do_not_save_to_config = True
        negative_box.do_not_save_to_config = True

        # one button for each page: it copies the prompt and the negative prompt of that page into the boxes above
        with gr.Row():
            for page in ["txt2img", "img2img"]:
                source_boxes = [prompt_boxes.get(f"{page}_prompt"), prompt_boxes.get(f"{page}_neg_prompt")]
                if None in source_boxes:  # should not happen; without the boxes there is nothing to copy
                    continue
                copy_button = gr.Button(f"From {page}")
                copy_button.click(copy_prompts, inputs=source_boxes, outputs=[prompt_box, negative_box], show_progress="hidden")

        with gr.Row():
            check_button = gr.Button("Check tags", variant="primary")
            # off until a check runs
            stop_button = gr.Button("Stop", interactive=False)
            # off until a check has ended and a table has content (see make_button_states)
            save_button = gr.Button("Save tags", interactive=False)

        # the message of "Save tags" is shown right below the buttons
        save_message = gr.HTML()

        tag_message = gr.HTML()
        sort_radio = gr.Radio(SORT_CHOICES, value=SORT_CHOICES[0], label="Sort tags by (most posts first)")
        gr.Markdown("**Prompt: tags**")
        prompt_tag_table = gr.Dataframe(headers=TAG_HEADERS, datatype=TAG_DATATYPES, type="array", interactive=False, wrap=True, elem_classes=["prompt-analyzer-table"])
        gr.Markdown("**Negative prompt: tags**")
        negative_tag_table = gr.Dataframe(headers=TAG_HEADERS, datatype=TAG_DATATYPES, type="array", interactive=False, wrap=True, elem_classes=["prompt-analyzer-table"])

        # the bar, the tables and the three buttons are all outputs of the check, and Gradio's own bar is switched off.
        # The check itself sets the states of the three buttons with every answer (see make_button_states).
        check_event = check_button.click(
            check_tags_clicked,
            inputs=[prompt_box, negative_box, sort_radio],
            outputs=[tag_message, prompt_tag_table, negative_tag_table, check_button, stop_button, save_button],
            show_progress="hidden",
        )

        # a new choice sorts the tables that are already there
        sort_radio.change(
            sort_tables_clicked,
            inputs=[sort_radio, prompt_tag_table, negative_tag_table],
            outputs=[prompt_tag_table, negative_tag_table],
            show_progress="hidden",
        )

        # the two tables as CSV files (the folder is a setting)
        save_button.click(
            save_tags_clicked,
            inputs=[prompt_tag_table, negative_tag_table],
            outputs=[save_message],
            show_progress="hidden",
        )

        # "Stop" ends the running tag check (the answers so far are already in the cache and in the tables)
        # (a stopped check does not reach its last answer, so "Stop" sets the three buttons itself)
        stop_button.click(stop_clicked, inputs=[prompt_tag_table, negative_tag_table], outputs=[check_button, stop_button, save_button], cancels=[check_event], queue=False)

    # (content, title of the tab, id)
    return [(analyzer_tab, "Prompt Analyzer", "prompt_analyzer")]


script_callbacks.on_ui_tabs(on_ui_tabs)
