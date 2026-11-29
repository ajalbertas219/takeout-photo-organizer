@echo off
echo Installing PyInstaller...
python -m pip install --upgrade pyinstaller
echo Building the app...
python -m PyInstaller --noconfirm --onefile --windowed --name "Takeout Photo Organizer" photo_organizer.py
echo.
echo Done! Your app is in the "dist" folder: Takeout Photo Organizer.exe
pause
