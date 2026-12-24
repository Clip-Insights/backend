from django.contrib import admin
from .models import File, Folder

@admin.register(File)
class FileAdmin(admin.ModelAdmin):
    list_display = ('id', 'user_id', 'short_path', 'short_name', 'created_date', 'folder_id', 'size')
    search_fields = ('path', 'name')
    list_filter = ('created_date', 'size')
    readonly_fields = ('id', 'user_id', 'created_date', 'folder_id')
    fieldsets = (
        (None, {
            'fields': ('id', 'user_id', 'path', 'name', 'created_date', 'folder_id', 'size')
        }),
    )

    def short_path(self, obj):
        """Display the first 100 characters of the file path."""
        return obj.path[:100] + '...' if obj.path and len(obj.path) > 100 else obj.path or ''
    short_path.short_description = 'Path'

    def short_name(self, obj):
        """Display the first 100 characters of the file name."""
        return obj.name[:100] + '...' if obj.name and len(obj.name) > 100 else obj.name or ''
    short_name.short_description = 'Name'

@admin.register(Folder)
class FolderAdmin(admin.ModelAdmin):
    list_display = ('id', 'short_name', 'user_id', 'created_date')
    search_fields = ('name',)
    list_filter = ('created_date',)
    readonly_fields = ('id', 'created_date')
    fieldsets = (
        (None, {
            'fields': ('id', 'name', 'user_id', 'created_date')
        }),
    )

    def short_name(self, obj):
        """Display the first 100 characters of the folder name."""
        return obj.name[:100] + '...' if obj.name and len(obj.name) > 100 else obj.name or ''
    short_name.short_description = 'Name'