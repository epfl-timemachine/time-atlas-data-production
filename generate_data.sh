#!/bin/bash

set -e
shopt -s nullglob

# Step 1: Create and activate the virtual environment
if [[ ! -f data-production-venv/bin/activate ]]; then
    python3 -m venv data-production-venv
fi
source data-production-venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Function to run Python scripts in a directory
run_scripts_in_directory() {
    local dir=$1
    shift
    local exception_array=("$@")
    local data_type folder folder_name exception skip
    data_type=$(basename "$dir")
    echo "Generating data for $data_type"
    for folder in "$dir"/*; do
        if [ -d "$folder" ]; then
            folder_name=$(basename "$folder")
            # Check if folder is in exception array
            skip=false
            for exception in "${exception_array[@]}"; do
                if [ "$folder_name" = "$exception" ]; then
                    skip=true
                    echo "Skipping $folder_name (in exception list)"
                    break
                fi
            done
            if [ "$skip" = true ]; then
                continue
            fi
            (
                cd "$folder"
                scripts=(produce_*_v2.py)
                # The 1888 replacement rejects UUIDs shared by records and geometries.
                if [[ "$folder" == "rde/datasets/lausanne-1888-cadastre-renove" ]]; then
                    scripts=(produce_cadastre_renove_data.py)
                fi
                if (( ${#scripts[@]} == 0 )); then
                    scripts=(produce_*.py)
                fi
                if (( ${#scripts[@]} > 1 )); then
                    echo "Ambiguous producers in $folder: ${scripts[*]}" >&2
                    exit 1
                fi
                if (( ${#scripts[@]} == 1 )); then
                    echo "Running $folder/${scripts[0]}"
                    if [[ "$folder_name" == venice-1947-commercial-directory && ! -d /inputs ]]; then
                        python3 "${scripts[0]}" --input-dir src
                    else
                        python3 "${scripts[0]}"
                    fi
                fi
            )
        fi
    done
}

# Step 3: Run scripts in rde/areas
cd rde/areas
echo "Generating data for areas"
python3 produce_areas.py
echo ""
cd - > /dev/null


# Step 2: Run scripts in rde/maps
run_scripts_in_directory "rde/maps"

# Step 4: Run scripts in rde/datasets
run_scripts_in_directory "rde/datasets" "ludus-data" "switzerland-qbuildings"

# Step 5: Run script in rde/pois
cd rde/pois
echo "Generating Points of Interests object from the observations"
python3 merge_obs.py --only-boolean-candidates
echo ""
cd - > /dev/null

# Package the resolved dataset envelopes and their available shared RDEs.
python3 utils/export_dataset_streams.py

# Inform success
echo "Data generation completed successfully."

# Step 6: Validate data
pip install -r validation/requirements.txt
cd validation
# Propagate schema-lock and data validation failures to the caller.
python3 validate_data.py || exit $?

# Deactivate the project virtual environment
cd - > /dev/null
deactivate

echo "Data validation completed successfully."
