import sys

try:
    from pypdf import PdfReader
except ImportError:
    sys.stderr.write("Error: host-only dependency 'pypdf' is not installed in this container environment.\n")
    sys.exit(2)




reader = PdfReader(sys.argv[1])
if (reader.get_fields()):
    print("This PDF has fillable form fields")
else:
    print("This PDF does not have fillable form fields; you will need to visually determine where to enter data")
