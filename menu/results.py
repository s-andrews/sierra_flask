"""Find Sierra results without accepting filesystem paths from the client."""
import re
from dataclasses import dataclass
from pathlib import Path

from sierra import settings

OLB_FOLDERS = (
    "Data/Intensities/BaseCalls/GERALD*",
    "Data/C*Firecrest*/Bustard*/GERALD*",
    "Data/IPAR*/Bustard*/GERALD*",
    "Data/Intensities/Bustard*/GERALD*",
)
OLB_SKIP = re.compile(r"_(tiles\.txt|pair\.xml|qcalreport\.txt|anomaly\.txt|reanomraw\.txt|"
                      r"(export|extended|calsaf)\.txt(\.gz)?|error_pngs\.txt)$")

# Classification order matters where several rules match the same file.
TYPES = [
    (re.compile(pattern, re.I), label) for pattern, label in (
        (r"export\.txt(\.gz)?$", "Raw Mapped Sequence Data"),
        (r"sorted\.txt(\.gz)?$", "Sorted Mapped Sequence Data"),
        (r"\.run$|clusterflow\.txt$", "Clusterflow file"),
        (r"10X$|genes\.tsv|matrix\.mtx|barcodes\.tsv|web_summary\.html", "10X Genomics Results File"),
        (r"multiqc.*report\.html$", "MultiQC QC Report"),
        (r"^barcode.*\.(png|txt)$", "Barcode Splitting Results"),
        (r"fastqc.*\.zip$", "FastQC QC Archive"),
        (r"fastqc\.html$", "FastQC QC Report"),
        (r"screen\.html$", "FastQ Screen Report"),
        (r"_screen\.txt$", "Species Screen Results"),
        (r"_screen\.png$", "Species Screen Graph"),
        (r"tophat.*bam", "Tophat spliced mapped reads"),
        (r"align(ment)?_summary\.txt$", "Tophat Alignment Summary"),
        (r"bowtie", "Bowtie mapped reads"),
        (r"hicup_summary_report.*\.html$", "HiCUP Summary Report"),
        (r"(ditag_classification|ditag_size_distribution|uniques_cis-trans)\.png$", "HiCUP Ditag Result"),
        (r"sicup_report\.html$", "SiCUP Summary Report"),
        (r"bismark.*report\.txt$", "Bismark report file"),
        (r"C[Hp][GH]_([C]T)?O[TB].*bismark.*\.txt\.gz$", "Bismark methylation calls file"),
        (r"bismark.*\.(cov|bedGraph)$", "Bismark quantitation file"),
        (r"bismark.*\.M-bias", "Bismark M-bias file"),
        (r"bismark.*\.bam$", "Bismark aligned reads"),
        (r"bismark.*alignment_overview\.png$", "Bismark alignment overview"),
        (r"bismark.*\.html?$", "Bismark report summary file"),
        (r"bismark", "Bismark results file"),
        (r"trimming_report\.txt$", "Adapter trimming report"),
        (r"ASAP.*report", "ASAP differential mapping report"),
        (r"ASAP", "ASAP differentially mapped reads"),
        (r"\.bam$", "BAM format mapped reads"),
        (r"\.sam(\.gz)?$", "SAM format mapped reads"),
        (r"(\.f(ast)?q|_sequence\.txt)(\.gz)?$", "FastQ sequence file"),
        (r"\.[cv]loupe$", "Loupe Cell Browser File"),
        (r"cellranger\.tar$", "All Cellranger Output"),
        (r"filtered_feature_bc_matrix\.h5$", "Cellranger Gene Counts"),
        (r"molecule_info\.h5$", "Cellranger Molecule Info"),
        (r"\.png$", "PNG Image"),
    )
]


@dataclass
class Result:
    path: Path
    relative: str
    name: str
    kind: str
    size: int
    legacy: bool

    def matches(self, sequences):
        return all((code if self.legacy else f"_{code}_") in self.name for code in sequences)

    @property
    def directory(self):
        parent = Path(self.relative).parent
        if self.name != self.path.name:
            parent = parent.parent
        return parent.as_posix()

    @property
    def mime(self):
        return {".html": "text/html", ".htm": "text/html", ".png": "image/png",
                ".txt": "text/plain", ".run": "text/plain", ".tsv": "text/plain"}.get(self.path.suffix.lower())


def run_folder(name):
    # Some Sierra run names have a leading slash. Each run is a direct child.
    name = (name or "").strip("/")
    root = settings.get("DATA_FOLDER")
    if not root or not name or name in (".", "..") or "/" in name or "\x00" in name:
        return None
    folder = Path(root).expanduser().resolve() / name
    return folder if folder.is_dir() and not folder.is_symlink() else None


def regular(path):
    return path.is_file() and not path.is_symlink()


def folders(run):
    for pattern in ("*ligned/Project_*/Sample_*", *OLB_FOLDERS):
        legacy = pattern in OLB_FOLDERS
        for folder in sorted(run.glob(pattern)):
            if not folder.is_dir() or folder.resolve() != folder:
                continue
            if not legacy or regular(folder / "Summary.xml"):
                yield folder, legacy


def results(run, number):
    if not run or not number:
        return
    for folder, legacy in folders(run):
        pattern = f"s_{number}_*" if legacy else f"*_L00{number}_*"
        for entry in sorted(folder.glob(pattern)):
            name = entry.name
            if name.endswith(("_finished.txt", "_genomesize.xml")) or (legacy and OLB_SKIP.search(name)):
                continue
            if entry.is_symlink():
                continue
            if entry.is_dir() and name.endswith("fastqc"):
                path = entry / "fastqc_report.html"
                kind = "FastQC QC Report"
            else:
                path = entry
                kind = next((label for regex, label in TYPES if regex.search(name)), "Results file")
            if regular(path):
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                yield Result(path, path.relative_to(run).as_posix(), name, kind, size, legacy)
