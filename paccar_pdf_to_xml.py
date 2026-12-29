import os
import re
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext
from xml.sax.saxutils import escape
import fitz  # PyMuPDF


HEADER_FOOTER_PATTERNS = [
    r"^\d{1,2}/\d{1,2}/\d{2,4},\s*\d{1,2}:\d{2}\s*[AP]M$",
    r"^https?://rmi\.paccar\.net/.*$",
    r"^\$?\d+/\d+\$?$",
    r"^Content Viewer$",
    r"^Print Preview$",
    r"^\d{1,2}-\d{1,2}-\d{4}$",
    r"^M\d{6}\s*\d{2}/\d{2}/\d{4}$",
    r"^This information applies exclusively to the entered chassis number.*$",
    r"^cannot derive any rights from the information provided.*$",
    r"^[A-Z0-9]{17}$",  # 17-character VIN
]


def is_noise_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    for pat in HEADER_FOOTER_PATTERNS:
        if re.match(pat, s, re.IGNORECASE):
            return True
    return False


def xml_escape_keep_jpro(text: str) -> str:
    """Escapes XML characters and converts JPRO® to JPRO&#xae;."""
    text = text.replace("JPRO®", "__JPRO_REG__")
    text = escape(text)
    return text.replace("__JPRO_REG__", "JPRO&#xae;")


def normalize_terms(text: str) -> str:
    """Applies Noregon terminology conventions."""
    text = re.sub(r"\bDAVIE\b", "JPRO® or OEM Service Tool", text)
    text = re.sub(r"\bDTCs\b", "Fault Codes", text)
    text = re.sub(r"\bDTC\b", "Fault Code", text)
    text = re.sub(r"\bDTCS\b", "Fault Codes", text)
    text = re.sub(r"\bdear\b", "clear", text)  # common OCR typo
    text = re.sub(r"\bdeared\b", "cleared", text)
    return text


def replace_step_xrefs(text: str, step_map: dict, base_name: str) -> str:
    """Replaces 'Step 2A' references with <xref href='..._Step08.xml'/>."""
    escaped = xml_escape_keep_jpro(text)

    def repl(match):
        code = match.group(1).upper()
        if code in step_map:
            step_num = step_map[code]
            return f'<xref href="{base_name}_Step{step_num:02d}.xml"/>'
        return match.group(0)

    return re.sub(r"\bStep\s+(\d+[A-Z])\b", repl, escaped, flags=re.IGNORECASE)


def parse_pdf_steps(pdf_path: str):
    """Extracts intro notes, sub-steps, and figure pages from a PACCAR PDF."""
    doc = fitz.open(pdf_path)
    all_lines = []
    page_images = {}

    for page_idx in range(len(doc)):
        page = doc[page_idx]
        text = page.get_text("text")
        for raw_line in text.splitlines():
            if not is_noise_line(raw_line):
                all_lines.append((page_idx + 1, raw_line.strip()))

        # Track embedded images on pages 2+ (skipping tiny icons)
        imgs = []
        if page_idx >= 1:
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                pix = fitz.Pixmap(doc, xref)
                if pix.width >= 120 and pix.height >= 120:
                    imgs.append(xref)
                pix = None
        if imgs:
            page_images[page_idx + 1] = imgs

    # Find start of Step-by-Step troubleshooting
    start_idx = 0
    for i, (_, line) in enumerate(all_lines):
        if "Step-by-Step troubleshooting" in line or re.match(r"^Step\s+\d+[A-Z]\s*[-–]", line):
            start_idx = i
            break

    lines = all_lines[start_idx:]

    # Split into intro + individual sub-steps (Step 1A, Step 1B, ..., Step 2C)
    step_header_re = re.compile(r"^Step\s+(\d+[A-Z])\s*[-–]\s*(.+)$", re.IGNORECASE)
    section_header_re = re.compile(r"^Step\s+\d+\s*[-–]\s*(.+)$", re.IGNORECASE)

    intro_lines = []
    steps = []
    current_step = None

    for page_no, line in lines:
        m = step_header_re.match(line)
        if m:
            if current_step:
                steps.append(current_step)
            current_step = {
                "code": m.group(1).upper(),
                "title": m.group(2).strip(),
                "page": page_no,
                "lines": [],
            }
        elif section_header_re.match(line):
            # Top-level grouping like "Step 1 - Check..." -> skip as separate task
            continue
        else:
            if current_step is None:
                if line != "Step-by-Step troubleshooting":
                    intro_lines.append(line)
            else:
                current_step["lines"].append((page_no, line))

    if current_step:
        steps.append(current_step)

    return doc, intro_lines, steps, page_images


def parse_single_step_content(step_lines):
    """Splits a step's lines into context notes, action commands, and YES/NO branches."""
    notes = []
    actions = []
    yes_lines = []
    no_lines = []

    mode = "pre_action"  # pre_action -> action -> yes / no

    for _, line in step_lines:
        low = line.lower()
        if line == "Action":
            mode = "action"
            continue
        elif line == "YES":
            mode = "yes"
            continue
        elif line == "NO":
            mode = "no"
            continue
        elif line in ("i", "☐"):
            continue

        if mode == "pre_action":
            notes.append(line)
        elif mode == "action":
            actions.append(line)
        elif mode == "yes":
            yes_lines.append(line)
        elif mode == "no":
            no_lines.append(line)

    return notes, actions, yes_lines, no_lines


def build_ditamap_xml(base_name: str, num_steps: int) -> str:
    step_refs = "\n".join(
        f'        <topicref href="{base_name}_Step{i:02d}.xml"/>'
        for i in range(1, num_steps + 1)
    )
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE map PUBLIC "-//NOREGON//DTD DITA Map//EN" "NoregonMap.dtd">
<map xml:lang="en-us">
    <title>{escape(base_name)}</title>
    <topicmeta>
        <category>
            <keyword>SRC000</keyword>
            <msgnum>Dummy Map</msgnum>
        </category>
        <prodinfo>
            <prodname>Generic</prodname>
            <component>****</component>
            <series/>
        </prodinfo>
    </topicmeta>
    <topicref href="{escape(base_name)}_ap.xml"/>
    <topichead navtitle="Wiring">
        <topicref href="{escape(base_name)}_Connectors.xml"/>
        <topicref href="{escape(base_name)}_Schematics.xml"/>
        <topicref href="{escape(base_name)}_ECU.xml"/>
    </topichead>
    <topichead navtitle="Troubleshooting Steps">
{step_refs}
    </topichead>
    <topichead navtitle="Repairs"/>
</map>
'''


def build_step_xml(
    base_name: str,
    step_idx: int,
    step_data: dict,
    intro_lines: list,
    step_map: dict,
    fig_filename: str = None,
) -> str:
    task_id = f"{base_name}_Step{step_idx:02d}"
    title = xml_escape_keep_jpro(step_data["title"])
    notes, actions, yes_lines, no_lines = parse_single_step_content(step_data["lines"])

    # Build <context> block
    context_xml = ""
    context_parts = []
    if step_idx == 1 and intro_lines:
        warn_text = " ".join(intro_lines[:3])
        rest_notes = intro_lines[3:]
        context_parts.append(
            f'            <note type="warning" id="note_s01_warn_1">{xml_escape_keep_jpro(warn_text)}</note>'
        )
        if rest_notes:
            li_items = "\n".join(
                f"                    <li>{xml_escape_keep_jpro(n)}</li>" for n in rest_notes
            )
            context_parts.append(
                f'            <note type="notice" id="note_s01_notice_1"><ul>\n{li_items}\n                </ul></note>'
            )

    if notes:
        note_text = " ".join(notes)
        context_parts.append(
            f'            <note type="notice" id="note_s{step_idx:02d}_notice_1">{xml_escape_keep_jpro(note_text)}</note>'
        )

    if context_parts:
        context_xml = "        <context>\n" + "\n".join(context_parts) + "\n        </context>\n"

    # Build <steps> commands
    cmd_text = normalize_terms(f"Perform {step_data['title']}.")
    sub_bullets = []
    for a in actions:
        cleaned = re.sub(r"^\d+\.\s*", "", a).strip()
        if cleaned and not cleaned.endswith("?"):
            sub_bullets.append(normalize_terms(cleaned))

    itemgroup_xml = ""
    if sub_bullets:
        lis = "\n".join(
            f"                        <li>{xml_escape_keep_jpro(b)}</li>" for b in sub_bullets
        )
        itemgroup_xml += f"                <itemgroup>\n                    <ul>\n{lis}\n                    </ul>\n                </itemgroup>\n"

    if fig_filename:
        itemgroup_xml += (
            f'                <itemgroup><fig frame="all">\n'
            f'                        <title>{title} Figure 1</title>\n'
            f'                        <image href="{escape(fig_filename)}" scale="60"/>\n'
            f'                    </fig>\n'
            f'                </itemgroup>\n'
        )

    # Build YES / NO choice descriptions
    def format_branch(branch_lines):
        if not branch_lines:
            return "                            Continue with the next step."
        if len(branch_lines) == 1:
            return "                            " + replace_step_xrefs(
                normalize_terms(branch_lines[0]), step_map, base_name
            )
        items = "\n".join(
            "                                <li>"
            + replace_step_xrefs(normalize_terms(b), step_map, base_name)
            + "</li>"
            for b in branch_lines
        )
        return f"                            <ul>\n{items}\n                            </ul>"

    yes_desc = format_branch(yes_lines)
    no_desc = format_branch(no_lines)

    return f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE task PUBLIC "-//NOREGON//DTD DITA Composite//EN" "NoregonDitabase.dtd">
<task id="{escape(task_id)}" outputclass="Troubleshooting" xml:lang="en-us">
    <title>{title}</title>
    <taskbody>
        <prelreqs>
            <supequip>
                <supeqli>
                    <supequi>JPRO&#xae; Professional or OEM Service Tool</supequi>
                </supeqli>
            </supequip>
        </prelreqs>
{context_xml}        <steps>
            <step>
                <cmd>{xml_escape_keep_jpro(cmd_text)}</cmd>
{itemgroup_xml}                <choicetable frame="all" relcolwidth="1.0 2.79">
                    <chrow>
                        <choption>YES</choption>
                        <chdesc>
{yes_desc}
                        </chdesc>
                    </chrow>
                    <chrow>
                        <choption>NO</choption>
                        <chdesc>
{no_desc}
                        </chdesc>
                    </chrow>
                </choicetable>
            </step>
        </steps>
    </taskbody>
</task>
'''


class PaccarPdfToXmlApp:
    def __init__(self, root):
        self.root = root
        self.root.title("PACCAR PDF to DITA XML Coder 1.0")
        self.root.geometry("640x430")
        self.root.resizable(False, False)

        self.input_path = tk.StringVar()
        self.output_path = tk.StringVar()

        tk.Label(root, text="Input (PACCAR PDF File or Folder):").place(x=20, y=15)
        tk.Entry(root, textvariable=self.input_path, width=56).place(x=20, y=38)
        tk.Button(root, text="Select PDF", width=11, command=self.select_pdf).place(x=435, y=34)
        tk.Button(root, text="Select Folder", width=11, command=self.select_folder).place(x=530, y=34)

        tk.Label(root, text="Output Folder:").place(x=20, y=75)
        tk.Entry(root, textvariable=self.output_path, width=70).place(x=20, y=98)
        tk.Button(root, text="Browse", width=11, command=self.select_output).place(x=530, y=94)

        self.run_btn = tk.Button(
            root, text="Convert PDF to DITA XML", width=25, height=2,
            bg="#0078D7", fg="white", font=("Segoe UI", 10, "bold"),
            command=self.start_conversion
        )
        self.run_btn.place(x=215, y=142)

        tk.Label(root, text="Progress Log:").place(x=20, y=198)
        self.log_box = scrolledtext.ScrolledText(root, width=73, height=11, state="disabled")
        self.log_box.place(x=20, y=220)

    def log(self, msg):
        self.log_box.config(state="normal")
        self.log_box.insert(tk.END, msg + "\n")
        self.log_box.see(tk.END)
        self.log_box.config(state="disabled")

    def select_pdf(self):
        p = filedialog.askopenfilename(filetypes=[("PDF Files", "*.pdf")])
        if p:
            self.input_path.set(p)

    def select_folder(self):
        p = filedialog.askdirectory()
        if p:
            self.input_path.set(p)

    def select_output(self):
        p = filedialog.askdirectory()
        if p:
            self.output_path.set(p)

    def start_conversion(self):
        inp = self.input_path.get().strip()
        out = self.output_path.get().strip()
        if not inp or not os.path.exists(inp):
            messagebox.showerror("Error", "Please select a valid PDF file or folder.")
            return
        if not out:
            messagebox.showerror("Error", "Please select an output folder.")
            return

        os.makedirs(out, exist_ok=True)
        self.run_btn.config(state="disabled")
        threading.Thread(target=self.run_worker, args=(inp, out), daemon=True).start()

    def run_worker(self, inp, out):
        pdf_files = []
        if os.path.isfile(inp) and inp.lower().endswith(".pdf"):
            pdf_files.append(inp)
        elif os.path.isdir(inp):
            for f in sorted(os.listdir(inp)):
                if f.lower().endswith(".pdf"):
                    pdf_files.append(os.path.join(inp, f))

        if not pdf_files:
            self.log("No PDF files found.")
            self.run_btn.config(state="normal")
            return

        for pdf_path in pdf_files:
            base_name = os.path.splitext(os.path.basename(pdf_path))[0]
            self.log(f"Converting: {base_name}.pdf")

            try:
                doc, intro_lines, steps, page_images = parse_pdf_steps(pdf_path)
                if not steps:
                    self.log(f"  No 'Step 1A / 1B...' sections found in {base_name}.pdf")
                    doc.close()
                    continue

                pdf_out_dir = os.path.join(out, base_name)
                os.makedirs(pdf_out_dir, exist_ok=True)

                # Map PACCAR step codes (1A, 1B, ..., 2A) -> Step01, Step02, ..., Step08
                step_map = {s["code"]: idx for idx, s in enumerate(steps, start=1)}

                # Write .ditamap
                map_xml = build_ditamap_xml(base_name, len(steps))
                with open(os.path.join(pdf_out_dir, f"{base_name}.ditamap"), "w", encoding="utf-8") as f:
                    f.write(map_xml)

                # Write each StepXX.xml
                used_img_pages = set()
                for idx, step_data in enumerate(steps, start=1):
                    fig_filename = None
                    pg = step_data["page"]
                    if pg in page_images and pg not in used_img_pages:
                        xref = page_images[pg][0]
                        pix = fitz.Pixmap(doc, xref)
                        if pix.n - pix.alpha > 3:
                            pix = fitz.Pixmap(fitz.csRGB, pix)
                        fig_filename = f"{base_name}_P{pg:03d}_fig01.png"
                        pix.save(os.path.join(pdf_out_dir, fig_filename))
                        pix = None
                        used_img_pages.add(pg)

                    step_xml = build_step_xml(
                        base_name, idx, step_data, intro_lines, step_map, fig_filename
                    )
                    out_file = os.path.join(pdf_out_dir, f"{base_name}_Step{idx:02d}.xml")
                    with open(out_file, "w", encoding="utf-8") as f:
                        f.write(step_xml)

                doc.close()
                self.log(f"  Created map + {len(steps)} Step XML files in: {pdf_out_dir}")

            except Exception as e:
                self.log(f"  Error converting {base_name}.pdf: {e}")

        self.log("\nAll conversions complete!")
        self.run_btn.config(state="normal")
        messagebox.showinfo("Complete", "PDF to DITA XML conversion finished!")


if __name__ == "__main__":
    root = tk.Tk()
    app = PaccarPdfToXmlApp(root)
    root.mainloop()
