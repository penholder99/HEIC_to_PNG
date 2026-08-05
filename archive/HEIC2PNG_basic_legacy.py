import os
import csv
import shutil
from datetime import datetime
from PIL import Image
import pillow_heif

# Register HEIF opener with PIL
pillow_heif.register_heif_opener()

# Root directory to scan
directory = r"C:\Users\vmcnulty\OneDrive - mca-svc.com\Pictures"
converted_folder_name = "Converted HEIC"
converted_folder_path = os.path.join(directory, converted_folder_name)

# Create "Converted HEIC" folder if it doesn't exist
os.makedirs(converted_folder_path, exist_ok=True)

# Prepare data structures
existing_png_basenames = set()
log_data = []
heic_files = []

# First pass: collect PNG base names, HEIC files, and log PNGs
for root, dirs, files in os.walk(directory):
    if converted_folder_name in os.path.relpath(root, directory).split(os.sep):
        continue  # Skip "Converted HEIC" folder
    for file in files:
        file_path = os.path.join(root, file)
        file_name, file_ext = os.path.splitext(file)
        file_ext = file_ext.lower()
        base_name = file_name.lower()

        if file_ext == ".png":
            existing_png_basenames.add(base_name)
            log_data.append([file_name + file_ext, "", file_path, file_ext, "PNG file found"])
        elif file_ext == ".heic":
            heic_files.append((file_name + file_ext, file_path, base_name, root))
        else:
            log_data.append([file_name + file_ext, "", file_path, file_ext, "Not a HEIC file"])

# Process HEIC files
for file_name, file_path, base_name, root in heic_files:
    png_file_name = ""
    comment = ""
    original_path = file_path

    if base_name in existing_png_basenames:
        comment = "Existing PNG"
    else:
        try:
            with Image.open(file_path) as img:
                png_path = os.path.splitext(file_path)[0] + ".png"
                img.save(png_path, "PNG")
                png_file_name = os.path.basename(png_path)
                existing_png_basenames.add(base_name)
                comment = "Converted"
                # Move the original HEIC file to the "Converted HEIC" folder
                new_heic_path = os.path.join(converted_folder_path, os.path.basename(file_path))
                shutil.move(file_path, new_heic_path)
        except Exception as e:
            comment = f"Error during conversion: {e}"

    log_data.append([file_name, png_file_name, original_path, ".heic", comment])

# Generate CSV log file with timestamp
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
log_filename = f"{timestamp}_HEIC2PNG_Log.csv"
log_filepath = os.path.join(directory, log_filename)

# Write log to CSV
with open(log_filepath, mode='w', newline='', encoding='utf-8') as csvfile:
    writer = csv.writer(csvfile)
    writer.writerow(["File Name", "PNG File Name", "Original HEIC File Path", "File Extension", "Comment"])
    writer.writerows(log_data)

print(f"Conversion completed. Log saved to {log_filepath}")
