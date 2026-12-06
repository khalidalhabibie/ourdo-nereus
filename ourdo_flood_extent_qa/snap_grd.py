"""ESA SNAP GPT orchestration of local GRD preprocessing; no GEE or server.

The generated SNAP 13 graph is a *beta contract*, not yet executed against
real ESA SNAP/Sentinel-1 GRD in the build environment. Analysts must inspect
orbit/polarisation metadata and test against genuine GRD before production.
"""
import os
from pathlib import Path
import re
import subprocess
import time
# Only used for generating SNAP graphs, and for parsing size-bounded SAFE
# manifests after explicit DTD/entity rejection. This avoids a mandatory
# defusedxml dependency not guaranteed by QGIS on Windows.
import xml.etree.ElementTree as ET  # nosec B405
from zipfile import ZipFile, BadZipFile

MAX_SAFE_MANIFEST_BYTES = 5_000_000
FORBIDDEN_XML_DECLARATION = re.compile(rb'<!\s*(?:DOCTYPE|ENTITY)\b', re.IGNORECASE)

S1_GRD_NAME=re.compile(r'^S1[ABC]_IW_GRD[HF]_1S[DS][VH]_\d{8}T\d{6}_\d{8}T\d{6}_\d{6}_[0-9A-F]{6}_[0-9A-F]{4}', re.I)


def _manifest_from_path(filename):
    p=Path(filename).expanduser().resolve()
    if p.is_dir() and p.suffix.upper()=='.SAFE':
        manifest=p/'manifest.safe'
        if not manifest.is_file():
            raise ValueError('SAFE directory has no manifest.safe')
        if manifest.stat().st_size > MAX_SAFE_MANIFEST_BYTES:
            raise ValueError('SAFE manifest is suspiciously large')
        return p,str(manifest),manifest.read_bytes()
    if p.is_file() and p.name.lower()=='manifest.safe' and p.parent.suffix.upper()=='.SAFE':
        if p.stat().st_size > MAX_SAFE_MANIFEST_BYTES:
            raise ValueError('SAFE manifest is suspiciously large')
        return p.parent,str(p),p.read_bytes()
    if p.is_file() and p.suffix.lower()=='.zip':
        try:
            with ZipFile(p) as archive:
                names=[s for s in archive.namelist() if s.lower().endswith('.safe/manifest.safe')]
                if len(names)!=1:
                    raise ValueError('ZIP must contain precisely one Sentinel-1 .SAFE/manifest.safe')
                info=archive.getinfo(names[0])
                if info.file_size>MAX_SAFE_MANIFEST_BYTES:
                    raise ValueError('SAFE manifest is suspiciously large')
                return p,str(p),archive.read(info)
        except BadZipFile as exc:
            raise ValueError('Not a valid Sentinel-1 SAFE ZIP') from exc
    raise ValueError('Choose Sentinel-1 GRD .SAFE directory, manifest.safe, or original .SAFE.zip archive')


def _element_texts(root, localname):
    return [(x.text or '').strip() for x in root.iter() if x.tag.split('}')[-1]==localname and x.text]


def inspect_safe(filename):
    """Validate SAFE product and expose orbit metadata when reliably present.

    Sentinel SAFE schemas vary; return unknown instead of guessing metadata.
    """
    path, gpt_source, xml=_manifest_from_path(filename)
    name=path.name
    if name.lower()=='manifest.safe':
        name=path.parent.name
    if not S1_GRD_NAME.match(name):
        raise ValueError('SAFE product name must be Sentinel-1 IW GRD (not SLC/OCN)')
    # ESA SAFE manifests do not require a DTD. Block entity expansion and
    # external declarations before the stdlib parser sees analyst-supplied XML.
    # Reject UTF-16/NUL byte streams, which could conceal those declarations.
    if len(xml) > MAX_SAFE_MANIFEST_BYTES:
        raise ValueError('SAFE manifest is suspiciously large')
    if b'\x00' in xml or FORBIDDEN_XML_DECLARATION.search(xml):
        raise ValueError('SAFE XML cannot contain DTD/entity declarations or NUL bytes')
    try:
        root=ET.fromstring(xml)  # nosec B314 - bounded, DTD/entity-free input
    except ET.ParseError as exc:
        raise ValueError('Invalid Sentinel-1 SAFE manifest XML') from exc
    platform=name[:3]
    pol_tag=name.split('_')[3]  # 1SDV, 1SSV etc
    polarizations=('VV','VH') if pol_tag[-1].upper()=='V' and pol_tag[-2].upper()=='D' else None
    # 1SDV means dual VV/VH, 1SSV means VV-only. D + H means HH/HV.
    if pol_tag.upper().endswith('DV'):
        polarizations=('VV','VH')
    elif pol_tag.upper().endswith('SV'):
        polarizations=('VV',)
    elif pol_tag.upper().endswith('DH'):
        polarizations=('HH','HV')
    elif pol_tag.upper().endswith('SH'):
        polarizations=('HH',)
    # UTC from ESA filename S1A_IW_GRDH_1SDV_YYYY...
    components=name.split('_')
    started=components[4] if len(components)>4 else None
    passes=[x.upper() for x in _element_texts(root,'pass') if x.upper() in ('ASCENDING','DESCENDING')]
    rel=[]
    for element in root.iter():
        if element.tag.split('}')[-1]=='relativeOrbitNumber' and element.text:
            try:
                rel.append(int(element.text.strip()))
            except ValueError:
                continue
    rel=sorted(set(rel))
    return {'source':gpt_source,'name':name,'platform':platform,'polarizations':polarizations,
            'start_utc':started,'pass':passes[0] if len(set(passes))==1 and passes else None,
            'relative_orbit':rel[0] if len(rel)==1 else None,
            'manifest_present':True}


def verify_safe_pair(before, after, polarization):
    a,b=inspect_safe(before),inspect_safe(after)
    if a['platform']!=b['platform']:
        raise ValueError('Before/after GRD must come from same spacecraft for this beta')
    if polarization not in ('VV','VH') or polarization not in (a['polarizations'] or ()) or polarization not in (b['polarizations'] or ()):
        raise ValueError('Selected polarization must exist in both GRD products (VV/VH)')
    if a['pass'] is None or b['pass'] is None or a['relative_orbit'] is None or b['relative_orbit'] is None:
        raise ValueError('Cannot confirm pass and relative orbit from SAFE manifest; inspect source metadata in SNAP')
    if a['pass']!=b['pass'] or a['relative_orbit']!=b['relative_orbit']:
        raise ValueError('GRD scenes are not same pass and relative orbit; select comparable acquisitions')
    if a['start_utc']>=b['start_utc']:
        raise ValueError('GRD before acquisition must occur before after acquisition')
    return a,b


def find_gpt(gpt_path):
    import shutil
    cmd = Path(gpt_path) if str(gpt_path).strip() else None
    if cmd is None:
        located=shutil.which('gpt') or shutil.which('gpt.exe')
        if not located:
            raise FileNotFoundError('Install ESA SNAP with Sentinel-1 Toolbox, then select SNAP bin/gpt(.exe)')
        cmd=Path(located)
    cmd=cmd.expanduser().resolve()
    # Executable only: Windows shell wrappers (.bat/.cmd) are unsafe with
    # variable graph paths even when Popen specifies shell=False.
    if not cmd.is_file() or (cmd.suffix.lower() not in ('','.exe')):
        raise FileNotFoundError('GPT executable not found; point to SNAP installation bin/gpt(.exe)')
    return cmd


def _node(graph, identifier, operator, src=None, params=None):
    node=ET.SubElement(graph,'node',id=identifier)
    ET.SubElement(node,'operator').text=operator
    sources=ET.SubElement(node,'sources')
    if src:
        ET.SubElement(sources,'sourceProduct',refid=src)
    p=ET.SubElement(node,'parameters',{'class':'com.bc.ceres.binding.dom.XppDomElement'})
    for key,val in (params or {}).items():
        ET.SubElement(p,key).text=str(val)
    return node


def build_snap_graph(source_path, output_file, *, polarization, bbox, pixel_spacing=20):
    """Generate a standard SNAP Graph Processing Tool XML for one GRD scene.

    Output is calibrated, terrain-corrected SIGMA0 dB. Not gamma0 RTC.
    """
    from .local_sar import validate_bbox
    bounds=validate_bbox(bbox)
    if bounds is None:
        raise ValueError('An AOI bbox is required before full-GRD processing')
    if polarization not in ('VV','VH') or not 10<=pixel_spacing<=100:
        raise ValueError('Choose VV/VH and pixel spacing 10–100 metres')
    graph=ET.Element('graph',id='OurdoSentinel1GRD')
    ET.SubElement(graph,'version').text='1.0'
    _node(graph,'read','Read',params={'file':str(source_path)})
    _node(graph,'orbit','Apply-Orbit-File','read',{'orbitType':'Sentinel Precise (Auto Download)','continueOnFail':'false'})
    _node(graph,'border','Remove-GRD-Border-Noise','orbit',{'selectedPolarisations':polarization})
    _node(graph,'thermal','ThermalNoiseRemoval','border',{'removeThermalNoise':'true','selectedPolarisations':polarization})
    _node(graph,'calibration','Calibration','thermal',{'outputSigmaBand':'true',
         'outputImageScaleInDb':'false','selectedPolarisations':polarization})
    _node(graph,'terrain','Terrain-Correction','calibration',{'demName':'SRTM 1Sec HGT',
         'pixelSpacingInMeter':str(pixel_spacing),'imgResamplingMethod':'BILINEAR_INTERPOLATION',
         'saveSelectedSourceBand':'false'})
    _node(graph,'db','LinearToFromdB','terrain')
    west,south,east,north=bounds
    # Geographic subset limits processing/output to analyst-selected QGIS AOI.
    wkt=(f'POLYGON(({west} {south},{east} {south},{east} {north},'
         f'{west} {north},{west} {south}))')
    _node(graph,'subset','Subset','db',{'geoRegion':wkt})
    _node(graph,'write','Write','subset',{'file':str(output_file),'formatName':'GeoTIFF'})
    return ET.tostring(graph,encoding='utf-8',xml_declaration=True)


def preprocess_grd_pair(before, after, *, gpt, polarization, bbox, output_dir, pixel_spacing=20,
                        runner=None, cancel_checker=None):
    """Run SNAP GPT twice with no shell, preserving raw product input unchanged.

    Every run writes to a *new empty folder*; failure never publishes a mask.
    """
    first,second=verify_safe_pair(before,after,polarization)
    executable=find_gpt(gpt)
    output=Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True,exist_ok=True)
    result={}
    for label,item in (('before',first),('after',second)):
        target=output/f'snap_{label}_{polarization.lower()}_sigma0_db.tif'
        graph_path=output/f'snap_{label}_graph.xml'
        if target.exists() or graph_path.exists():
            raise FileExistsError('Previous SNAP outputs exist; choose a new empty work folder')
        graph_path.write_bytes(build_snap_graph(item['source'],target,polarization=polarization,
                                              bbox=bbox,pixel_spacing=pixel_spacing))
        # No shell. The Windows .bat wrapper is not accepted by default to avoid quoting issues.
        command=[str(executable),str(graph_path),'-e','-c','256M','-q','2']
        if runner is not None:  # deterministic unit-test orchestration
            try:
                completed=runner(command,capture_output=True,text=True,timeout=7200,check=False)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f'SNAP {label} exceeded 2 hours; inspect memory/disk and smaller AOI') from exc
            returncode=completed.returncode
            detail=(completed.stderr or completed.stdout or '')[-1600:]
        else:  # real GPT: stream logs to disk, allow QgsTask cancellation
            log=output/f'snap_{label}_gpt.log'
            with log.open('w',encoding='utf-8',errors='replace') as stream:
                # Checked local SNAP GPT executable, fixed argument vector, no shell.
                process=subprocess.Popen(command,stdout=stream,stderr=subprocess.STDOUT,  # nosec B603
                                         stdin=subprocess.DEVNULL,shell=False)  # nosec B603
                deadline=time.monotonic()+7200
                try:
                    while process.poll() is None:
                        if cancel_checker and cancel_checker():
                            raise RuntimeError('SNAP task cancelled by user (partial output is NOT accepted)')
                        if time.monotonic()>=deadline:
                            raise RuntimeError('SNAP GPT processing exceeded 2 hours; reduce AOI or check memory/disk')
                        time.sleep(.5)
                    returncode=process.returncode
                except Exception:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=8)
                    raise
            detail=log.read_text(encoding='utf-8',errors='replace')[-1600:]
        if returncode!=0 or not target.is_file():
            raise RuntimeError(f'SNAP {label} GPT failed; check SNAP version/operators, DEM/orbit access and raw GRD. Log tail: {detail}')
        result[label]=str(target)
    return result,{'before':first,'after':second,'gpt_path':str(executable),
                   'polarization':polarization,'pixel_spacing_m':pixel_spacing,
                   'preprocess':'SNAP sigma0 dB (not radiometric terrain-flattened gamma0)'}
